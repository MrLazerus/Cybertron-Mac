// "Add a team": the shell of a gallery. Ready-made teams come later; until then it shows what is planned, and
// offers the two ways to start that work today.

import { h, button, replace } from '../dom.js';
import { nextId } from '../forms.js';
import { openModal } from '../modal.js';

const GROUPS = [
  { label: 'Product & Engineering', teams: [
    ['Software Engineering', 'Plans, builds, reviews and tests changes to software.'],
    ['Data & Analytics', 'Prepares data, answers questions with it and builds reports.'],
    ['Research & Insights', 'Collects sources, compares them and writes down what follows.'],
  ] },
  { label: 'Growth & Customers', teams: [
    ['Marketing', 'Plans campaigns and prepares what goes out.'],
    ['Content Studio', 'Writes, edits and illustrates texts, posts and pages.'],
    ['Sales', 'Finds possible customers and prepares offers and follow-ups.'],
    ['Customer Support', 'Drafts answers to customers and passes hard cases on.'],
  ] },
  { label: 'Business Operations', teams: [
    ['Finance & Accounting', 'Sorts invoices, checks numbers and prepares reports.'],
    ['Legal & Compliance', 'Reads contracts and rules and points out what needs a closer look.'],
    ['People & HR', 'Prepares job posts, onboarding and answers about policies.'],
    ['Operations & Projects', 'Keeps plans, tasks and dates together.'],
    ['Procurement & Vendors', 'Compares offers and keeps track of suppliers and contracts.'],
    ['Executive Office', 'Prepares briefings, agendas and decisions.'],
  ] },
  { label: 'IT & Infrastructure', teams: [
    ['Platform & DevOps', 'Looks after servers, deployments and monitoring.'],
    ['Microsoft Infrastructure', 'Looks after Windows, Microsoft 365, Entra ID and Azure.'],
  ] },
];

/** actions: {starter(), unit()} for the two buttons. */
export function openTeamGallery(actions) {
  const panel = h('div', { class: 'gallery-cards', role: 'tabpanel', id: nextId('gallery'), tabIndex: 0 });
  const tabs = GROUPS.map((group) => h('button', { type: 'button', role: 'tab', class: 'tab', id: nextId('gallery-tab'), 'aria-controls': panel.id, text: group.label }));

  function show(index, focus = false) {
    tabs.forEach((tab, i) => {
      tab.classList.toggle('is-active', i === index);
      tab.setAttribute('aria-selected', String(i === index));
      tab.tabIndex = i === index ? 0 : -1;
    });
    panel.setAttribute('aria-labelledby', tabs[index].id);
    replace(panel, GROUPS[index].teams.map(([name, text]) => h('article', { class: 'card team-card gallery-card' },
      h('div', { class: 'form-head' }, h('h3', { text: name }), h('span', { class: 'badge', text: 'Coming later' })), h('p', { class: 'hint', text }))));
    if (focus) tabs[index].focus();
  }
  tabs.forEach((tab, index) => {
    tab.addEventListener('click', () => show(index));
    tab.addEventListener('keydown', (e) => {
      const to = { ArrowRight: index + 1, ArrowLeft: index - 1, Home: 0, End: tabs.length - 1 }[e.key];
      if (to === undefined) return;
      e.preventDefault();
      show((to + tabs.length) % tabs.length, true);
    });
  });

  const start = (action) => () => {
    modal.close();
    action();
  };
  const modal = openModal({
    title: 'Add a team',
    cls: 'modal-lg',
    body: [
      h('p', { class: 'modal-text', text: 'Ready-made teams are planned for a later version. This is what they will cover.' }),
      h('div', { class: 'tabs gallery-tabs', role: 'tablist', 'aria-label': 'Groups of teams' }, tabs), panel,
    ],
    actions: [button('Add starter units', { icon: 'bolt', onClick: start(actions.starter) }), button('Add an empty unit', { icon: 'plus', cls: 'primary', onClick: start(actions.unit) })],
  });
  show(0, true);
}
