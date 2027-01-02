// "Add a team": the shell of a gallery. Ready-made teams come later; until then it shows what is planned, and
// offers the two ways to start that work today.

import { h, button, replace } from '../dom.js';
import { nextId } from '../forms.js';
import { openModal } from '../modal.js';

const GROUPS = [
  { label: 'Research', teams: [['Market research', 'Collects sources, compares them and writes a summary.'], ['Literature watch', 'Follows a topic and reports what is new.']] },
  { label: 'Engineering', teams: [['Feature team', 'Plans, builds and reviews a change.'], ['Bug triage', 'Sorts reports and finds the cause.']] },
  { label: 'Marketing and sales', teams: [['Campaign team', 'Writes, checks and plans posts and mails.'], ['Lead research', 'Finds and prepares possible customers.']] },
  { label: 'Finance', teams: [['Bookkeeping', 'Sorts receipts and prepares reports.']] },
  { label: 'Support', teams: [['Help desk', 'Answers questions and passes hard ones on.']] },
  { label: 'Personal', teams: [['Home office', 'Plans trips, mails and appointments.']] },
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
