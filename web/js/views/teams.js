// The Teams view (#/teams): frame, tabs and data for its four pages. Each page is mount(container, ctx, route) →
// {update(), setRoute(route), destroy()}. update() runs after every load and when a program changes; it has to
// patch what is on screen, never to rebuild it.

import { api, errorText } from '../api.js';
import { add, h, button, icon, replace, debounce } from '../dom.js';
import { state, scope, getProgram } from '../store.js';
import { TEAM_PAGES, createLoader, teamsHash } from '../teams-model.js';
import { setText } from './teams-parts.js';
import { mountTeamOrg } from './teams-org.js';
import { mountTeamLinks } from './teams-links.js';
import { mountTeamMessages } from './teams-messages.js';
import { mountTeamNeeds } from './teams-needs.js';

const MOUNTS = { org: mountTeamOrg, links: mountTeamLinks, messages: mountTeamMessages, needs: mountTeamNeeds };

/** outer: {navigate(route), openSettings(tab), newProgram()}. Returns {setRoute(route), destroy()}. */
export function mountTeams(container, route, outer) {
  const subs = scope();
  let data = null; // the last answer of GET /api/teams
  let current = null; // {id, view}
  let wanted = route;
  let dead = false;

  const light = h('span', { class: 'light', 'aria-hidden': 'true' });
  const stateText = h('span', { text: 'Loading…' });
  const needsCount = h('span', { class: 'count', hidden: true });
  const tabs = new Map(TEAM_PAGES.map((page) => [page.id, h('a', { class: 'tab', href: teamsHash({ page: page.id }) },
    h('span', { text: page.label }), page.id === 'needs' ? needsCount : null)]));
  const problem = h('p');
  const problemBox = h('div', { class: 'callout callout-warn team-problem', role: 'alert', hidden: true }, icon('warn'), h('div', null, problem));
  const body = h('div', { class: 'scroll-view team-body' });
  const root = h('section', { class: 'teams-view', 'aria-label': 'Teams' },
    h('header', { class: 'teams-head' }, h('h1', { text: 'Teams' }), h('p', { class: 'teams-state', role: 'status' }, light, stateText)),
    h('nav', { class: 'tabs', 'aria-label': 'Teams sections' }, Array.from(tabs.values())),
    problemBox, body);
  add(container, root);
  document.title = 'Teams · CYBERTRON';

  const unitOf = (id) => (data ? data.units.find((u) => u.id === id) : null) || null;
  const programName = (id) => getProgram(id)?.name || `Program ${id}`;
  const ctx = {
    ...outer,
    /** The last answer of GET /api/teams. */
    get data() {
      return data;
    },
    unit: unitOf,
    programName,
    nameOf: (end) => (end.kind === 'unit' ? unitOf(end.id)?.name || `Unit ${end.id}` : programName(end.id)),
    /** POST /api/teams/changes on the revision on screen, or on the given one. */
    change: (changes, { dryRun = false, revision = data.revision } = {}) => api.post('/api/teams/changes', { revision, changes, dry_run: dryRun }),
    openChain: (id) => outer.navigate({ view: 'teams', page: 'messages', chainId: id }),
    openPage: (page) => outer.navigate({ view: 'teams', page, chainId: null }),
    /** Load GET /api/teams again; resolves after update() has run. */
    reload: createLoader(() => api.get('/api/teams'), (fresh) => {
      if (dead) return;
      data = fresh;
      renderHead();
      if (current) current.view.update();
      else show();
    }),
  };

  function renderHead() {
    const needs = data ? data.needs_you : state.teams.needs_you;
    needsCount.hidden = !needs;
    setText(needsCount, String(needs));
    tabs.get('needs').setAttribute('aria-label', needs ? `Needs you, ${needs} waiting` : 'Needs you');
    if (!data) return;
    light.className = `light ${data.problem ? 'bad' : data.enabled ? 'on' : ''}`;
    setText(stateText, data.problem ? 'Messages are stopped' : data.enabled ? 'Messages are on' : 'Messages are off');
    setText(problem, data.problem ? `No messages are sent or delivered. ${data.problem}` : '');
    problemBox.hidden = !data.problem;
  }

  function show() {
    const { page } = wanted;
    for (const [id, link] of tabs) {
      link.classList.toggle('is-active', id === page);
      if (id === page) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    }
    tabs.get(page).scrollIntoView({ block: 'nearest', inline: 'nearest' });
    if (!data) return;
    if (current && current.id === page) {
      current.view.setRoute(wanted);
      return;
    }
    if (current) current.view.destroy();
    replace(body);
    body.scrollTop = 0;
    current = { id: page, view: MOUNTS[page](body, ctx, wanted) };
  }

  function load() {
    ctx.reload().catch((err) => {
      if (dead) return;
      if (data) {
        console.warn('teams refresh failed', err);
        return;
      }
      replace(body, h('div', { class: 'state-block is-error' }, icon('warn', 'big'), h('p', { class: 'error-text', text: errorText(err) }),
        button('Retry', { icon: 'restart', onClick: load })));
    });
  }

  const loadSoon = debounce(() => {
    if (!dead) load();
  }, 120);
  const redrawSoon = debounce(() => {
    if (!dead && current) current.view.update();
  }, 60);
  for (const topic of ['teams', 'resync', 'team.chain', 'program.deleted']) subs.on(topic, loadSoon);
  for (const topic of ['program', 'programs', 'teams.unit']) subs.on(topic, redrawSoon); // names, pictures and status; a unit to show

  replace(body, h('div', { class: 'state-block' }, h('div', { class: 'spinner' }), h('p', { class: 'empty', text: 'Loading teams…' })));
  renderHead();
  show();
  load();

  return {
    setRoute(next) {
      wanted = next;
      show();
    },
    destroy() {
      dead = true;
      subs.dispose();
      if (current) current.view.destroy();
      root.remove();
    },
  };
}
