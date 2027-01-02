// "Add a team": the gallery of ready-made teams. One dialog with pages: the list (here), one team
// (teams-gallery-detail.js), its set-up and the making of it (-setup.js) and the test drive (-trial.js).

import { api, errorText, listOf } from '../api.js';
import { h, button, icon, replace, debounce } from '../dom.js';
import { nextId } from '../forms.js';
import { openModal } from '../modal.js';
import { getProgram, scope } from '../store.js';
import { countText, foundText, groupTeams, progressView, searchTeams, signatureView } from '../templates-model.js';
import { detailPage } from './teams-gallery-detail.js';
import { fitBadge, teamPicture, templateSelect, variantPicker } from './teams-gallery-parts.js';
import { madePage, setupPage, watchTeam } from './teams-gallery-setup.js';
import { trialPage } from './teams-gallery-trial.js';
import { setText } from './teams-parts.js';

/** The first page: search, groups and cards. */
function listPage(gallery) {
  const narrow = window.matchMedia('(max-width: 560px)');
  let group = 0;
  let chosen = ''; // the one team shown on a narrow window; '' for all
  let tabs = [];

  const search = h('input', { type: 'search', class: 'tpl-search-input', placeholder: 'Search teams and roles', 'aria-label': 'Search teams and roles', autocomplete: 'off', spellcheck: false });
  const picker = variantPicker(gallery.variant, (next) => {
    gallery.setVariant(next);
    renderCards();
  });
  const making = h('div', { class: 'callout', hidden: true });
  const tablist = h('div', { class: 'tabs gallery-tabs', role: 'tablist', 'aria-label': 'Groups of teams' });
  const pick = h('div', { class: 'tpl-pick' });
  const found = h('p', { class: 'hint', role: 'status' });
  const panel = h('div', { class: 'tpl-panel', id: nextId('gallery'), tabIndex: 0 });
  const sign = h('div', { class: 'tpl-sign' });
  const node = h('div', { class: 'tpl-page' },
    h('div', { class: 'tpl-bar' }, h('div', { class: 'tpl-search' }, icon('search'), search), picker.node),
    picker.panel, making, tablist, pick, found, panel, sign);
  const actions = [
    gallery.actions.starter ? button('Add starter units', { icon: 'bolt', cls: 'ghost', onClick: gallery.leave(() => gallery.actions.starter()) }) : null,
    gallery.actions.unit ? button('Add an empty unit', { icon: 'plus', onClick: gallery.leave(() => gallery.actions.unit()) }) : null,
  ].filter(Boolean);

  function card({ team, role }) {
    const open = h('button', { type: 'button', class: 'tpl-open', dataset: { team: team.id }, text: team.name, onClick: () => gallery.openDetail(team) });
    return h('li', { class: 'tpl-card' },
      teamPicture(team),
      h('div', { class: 'tpl-card-text' },
        h('h4', null, open),
        h('p', { class: 'hint', text: team.description }),
        role ? h('p', { class: 'tpl-hit', text: `Role: ${role}` }) : null,
        h('p', { class: 'tpl-facts' }, h('span', { class: 'hint', text: countText(team, gallery.variant) }), fitBadge(team.fit?.[gallery.variant]),
          team.in_use ? h('span', { class: 'hint', text: `In use: ${team.in_use}` }) : null,
          team.edited ? h('span', { class: 'badge badge-zip', text: 'Edited' }) : null)));
  }
  const cards = (items) => h('ul', { class: 'gallery-cards' }, items.map(card));
  const sections = (groups) => groups.map((g) => h('section', { class: 'tpl-group' }, h('h3', { class: 'label', text: g.label }), cards(g.items)));

  function selectTab(index, focus = false) {
    group = index;
    tabs.forEach((tab, i) => {
      tab.classList.toggle('is-active', i === index);
      tab.setAttribute('aria-selected', String(i === index));
      tab.tabIndex = i === index ? 0 : -1;
    });
    renderCards();
    if (focus) tabs[index].focus();
  }

  function renderCards() {
    const { groups, teams } = gallery.data;
    const query = search.value.trim();
    const all = groupTeams(groups, searchTeams(teams, query));
    const byTab = !query && !narrow.matches;
    tablist.hidden = !byTab;
    pick.hidden = Boolean(query) || !narrow.matches;
    found.hidden = !query;
    setText(found, query ? foundText(all.reduce((n, g) => n + g.items.length, 0)) : '');
    if (byTab && tabs.length) {
      panel.setAttribute('role', 'tabpanel');
      panel.removeAttribute('aria-label');
      panel.setAttribute('aria-labelledby', tabs[group].id);
      replace(panel, cards(all[group].items));
      return;
    }
    panel.setAttribute('role', 'region');
    panel.removeAttribute('aria-labelledby');
    panel.setAttribute('aria-label', query ? 'Teams that were found' : 'Teams');
    const shown = !query && chosen ? all.map((g) => ({ ...g, items: g.items.filter((i) => i.team.id === chosen) })).filter((g) => g.items.length) : all;
    replace(panel, shown.length ? sections(shown) : h('div', { class: 'state-block tpl-none' }, icon('search', 'big'), h('p', { class: 'empty', text: 'No team found' }),
      h('p', { text: 'Try another word, such as a task or a job title.' }),
      button('Clear search', { cls: 'small', onClick: () => {
        search.value = '';
        renderCards();
        search.focus();
      } })));
  }

  function renderFrame() {
    const { groups, teams, signature } = gallery.data;
    const shown = groupTeams(groups, teams.map((team) => ({ team })));
    group = Math.min(group, Math.max(0, shown.length - 1));
    tabs = shown.map((g, index) => {
      const tab = h('button', { type: 'button', role: 'tab', class: 'tab', id: nextId('gallery-tab'), 'aria-controls': panel.id }, h('span', { text: g.label }),
        h('span', { class: 'tpl-num', 'aria-label': `${g.items.length} teams`, text: String(g.items.length) }));
      tab.addEventListener('click', () => selectTab(index));
      tab.addEventListener('keydown', (e) => {
        const to = { ArrowRight: index + 1, ArrowLeft: index - 1, Home: 0, End: tabs.length - 1 }[e.key];
        if (to === undefined) return;
        e.preventDefault();
        selectTab((to + tabs.length) % tabs.length, true);
      });
      return tab;
    });
    replace(tablist, tabs);
    const select = templateSelect(gallery.data, { none: 'All teams', value: chosen });
    select.setAttribute('aria-label', 'Show one team');
    select.addEventListener('change', () => {
      chosen = select.value;
      renderCards();
    });
    replace(pick, select);
    const view = signatureView(signature);
    replace(sign, h('p', { class: ['tpl-sign-line', view.cls] }, icon('shield'), h('span', { text: view.text })),
      view.fingerprint ? h('p', { class: 'hint tpl-key', text: `Key: ${view.fingerprint}` }) : null);
    if (tabs.length) selectTab(group);
    else renderCards();
  }

  function renderMaking() {
    const team = gallery.making;
    making.hidden = !team;
    if (!team) return;
    const text = `${team.name} is being made: ${progressView(team).count}.`;
    if (making.querySelector('p')) setText(making.querySelector('p'), text);
    else replace(making, icon('bolt'), h('div', null, h('p', { text }), button('Show', { cls: 'small', onClick: () => gallery.openMade(gallery.making) })));
  }

  search.addEventListener('input', debounce(renderCards, 120));
  search.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape' || !search.value) return;
    e.preventDefault(); // clears the search first; pressed again it closes the gallery
    e.stopPropagation();
    search.value = '';
    renderCards();
  });
  const resized = () => renderCards();
  narrow.addEventListener('change', resized);
  renderFrame();
  renderMaking();

  return {
    node,
    title: 'Add a team',
    actions,
    renderMaking,
    /** New data from the server; the card with the focus keeps it. */
    refresh() {
      const id = panel.contains(document.activeElement) ? document.activeElement.dataset.team : null;
      const tab = tabs.indexOf(document.activeElement);
      renderFrame();
      if (id) this.focusTeam(id);
      else if (tab >= 0) tabs[tab]?.focus();
    },
    enter: () => {
      picker.set(gallery.variant);
      renderCards();
    },
    focusTeam(id) {
      const open = [...panel.querySelectorAll('.tpl-open')].find((b) => b.dataset.team === id);
      (open || search).focus();
    },
    focus: () => search.focus(),
    dispose: () => narrow.removeEventListener('change', resized),
  };
}

/** What is shown instead of the list while it loads, and when there are no teams to offer. */
function notePage(gallery, kids) {
  const node = h('div', { class: 'state-block' }, kids);
  const actions = [
    gallery.actions.starter ? button('Add starter units', { icon: 'bolt', onClick: gallery.leave(() => gallery.actions.starter()) }) : null,
    gallery.actions.unit ? button('Add an empty unit', { icon: 'plus', onClick: gallery.leave(() => gallery.actions.unit()) }) : null,
  ].filter(Boolean);
  return { node, title: 'Add a team', actions, focus() {} };
}

/** GET /api/teams in the shape the dialogs of Teams > Organisation want. */
function teamsData() {
  let data = null;
  return {
    get data() {
      return data;
    },
    async reload() {
      data = await api.get('/api/teams');
      return data;
    },
    programName: (id) => getProgram(id)?.name || `Program ${id}`,
  };
}

/**
 * actions: {navigate(route), openSettings(tab)}, and where they fit {starter(), unit()} for the two buttons.
 * template: the id of a team to open at once; parentId: the unit that is offered as its place, null for the top,
 * left out for the unit of the team's group.
 */
export function openTeamGallery(actions, { template = '', parentId } = {}) {
  const subs = scope();
  const stage = h('div', { class: 'tpl-stage' });
  const setups = new Map(); // team id → its set-up page, kept until the gallery is closed
  const ended = new Set(); // ids of teams an event has reported as ready or failed: an answer on its way may be older
  let page = null;
  let list = null;
  let lastTeam = '';
  let moving = false;
  let closing = false;
  let open = true;

  const gallery = {
    actions: { ...actions, parentId },
    data: null, // GET /api/templates
    making: null, // the team that is being made now
    variant: 'small',
    teams: teamsData(),
    requests: new Map(), // team id → what the user wrote for its test drive
    setVariant(next) {
      gallery.variant = next;
    },
    home: () => show(() => list || loading(), () => {
      if (list && lastTeam) list.focusTeam(lastTeam);
      else page.focus();
    }),
    openDetail(team) {
      lastTeam = team.id;
      return show(() => detailPage(gallery, gallery.data.teams.find((t) => t.id === team.id) || team));
    },
    openSetup(team) {
      lastTeam = team.id;
      return show(() => setupOf(team));
    },
    openTrial(team) {
      lastTeam = team.id;
      return show(() => {
        const setup = setupOf(team);
        setup.enter(); // the version may have been switched since the set-up page was last shown
        return trialPage(gallery, team, () => setup.choices());
      });
    },
    openMade(team) {
      lastTeam = team.template;
      return show(() => madePage(gallery, team));
    },
    reload,
    /** Promise<boolean>: false when the user wants to keep unsaved text. */
    async close() {
      if (!open) return true;
      if (page && page.canLeave && !(await page.canLeave())) return false;
      closing = true;
      modal.close();
      return true;
    },
    leave: (then) => async () => {
      if (await gallery.close()) then();
    },
  };

  function setupOf(team) {
    if (!setups.has(team.id)) setups.set(team.id, setupPage(gallery, team));
    return setups.get(team.id);
  }

  /** Put another page on the stage; the one there is asked first. */
  async function show(make, focus = null) {
    if (moving || !open) return;
    moving = true;
    try {
      if (page && page.canLeave && !(await page.canLeave())) return;
      if (!open) return;
      if (page && page.destroy) page.destroy();
      page = make();
      replace(stage, page.node);
      replace(modal.footer, page.actions);
      modal.footer.hidden = !page.actions.length;
      modal.setTitle(page.title);
      modal.body.scrollTop = 0;
      if (page.enter) page.enter();
      if (focus) focus();
      else page.focus();
    } finally {
      moving = false;
    }
  }

  const loading = () => notePage(gallery, [h('div', { class: 'spinner' }), h('p', { class: 'empty', text: 'Loading the teams…' })]);

  async function fetchData() {
    const [data, made] = await Promise.all([api.get('/api/templates'), api.get('/api/templates/teams').catch(() => null)]);
    gallery.data = { ...data, groups: listOf(data, 'groups'), teams: listOf(data, 'teams') };
    setMaking(listOf(made, 'teams').find((t) => t.state === 'making' && !ended.has(t.id)) || null);
  }

  function setMaking(team) {
    gallery.making = team;
    if (team) watchTeam(team);
    if (list) list.renderMaking();
  }

  async function load() {
    await show(loading);
    try {
      await fetchData();
    } catch (err) {
      await show(() => notePage(gallery, [icon('warn', 'big'), h('p', { class: 'error-text', text: errorText(err) }), button('Retry', { icon: 'restart', onClick: load })]));
      return;
    }
    if (!open) return;
    const { problem, teams } = gallery.data;
    if (problem || !teams.length) {
      await show(() => notePage(gallery, [icon('shield', 'big'), h('h3', { text: problem ? 'Ready-made teams are not available' : 'No ready-made teams' }),
        h('p', { text: problem || 'This version brings no ready-made teams. You can still add units and programs yourself.' })]));
      return;
    }
    list = listPage(gallery);
    const wanted = teams.find((t) => t.id === template);
    if (wanted) await gallery.openSetup(wanted);
    else await show(() => list);
  }

  /** The numbers on the cards, after a team was made or a text was edited. Never in the user's way. */
  async function reload() {
    try {
      await fetchData();
    } catch (err) {
      console.warn('teams not loaded', err);
      return;
    }
    if (open && list && gallery.data.teams.length) list.refresh();
  }

  const modal = openModal({
    title: 'Add a team',
    cls: 'modal-gallery',
    body: stage,
    guard: () => {
      if (closing || !page || !page.isDirty || !page.isDirty()) return true;
      gallery.close();
      return false;
    },
    onClose: () => {
      open = false;
      subs.dispose();
      if (page && page.destroy) page.destroy();
      if (list) list.dispose();
      for (const setup of setups.values()) setup.dispose();
      setups.clear();
    },
  });
  subs.on('template.team', (team) => {
    if (team.state !== 'making') ended.add(team.id);
    if (team.state === 'making') setMaking(team);
    else if (gallery.making && gallery.making.id === team.id) setMaking(null);
    // The next team of this kind starts with a clean form, unless the user has begun to fill it in meanwhile.
    // After a failure the form is kept for another try.
    const setup = setups.get(team.template);
    if (team.state === 'ready' && setup && setup !== page && setup.sent === team.id) {
      setup.dispose();
      setups.delete(team.template);
    }
  });
  subs.on('resync', () => { // the end of a team may have been missed
    if (list) reload();
  });
  load();
}
