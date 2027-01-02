// What the pages of the gallery share: the head of a page, the switch between Small and Large, the sign for how
// well the models fit, a tick box with an information button, and the list of teams for compact places.

import { h, button, hasIcon, icon } from '../dom.js';
import { nextId, segmented } from '../forms.js';
import { infoButton } from '../info.js';
import { VARIANTS, VARIANT_INFO, fitView, groupTeams, teamIcon } from '../templates-model.js';

export const teamPicture = (team) => h('span', { class: 'tpl-icon', 'aria-hidden': 'true' }, icon(teamIcon(team, hasIcon)));

/** A dot with words: the colour is never the only sign. */
export function fitBadge(level) {
  const view = fitView(level);
  return h('span', { class: ['tpl-fit', view.cls] }, h('span', { class: 'tpl-fit-dot', 'aria-hidden': 'true' }), h('span', { text: view.text }));
}

/** The head of a page inside the gallery: {node, heading}. The heading takes the focus when the page opens. */
export function pageHead(team, { title, text = '', back, backLabel = 'Back', side = null }) {
  const heading = h('h3', { class: 'tpl-heading', tabIndex: -1, id: nextId('tpl-page'), text: title });
  const node = h('header', { class: 'tpl-head' },
    button(backLabel, { icon: 'back', cls: 'ghost small tpl-back', onClick: back }),
    h('div', { class: 'tpl-head-row' }, teamPicture(team), h('div', { class: 'tpl-head-text' }, heading, text ? h('p', { class: 'hint', text }) : null), side));
  return { node, heading };
}

/** Small | Large with its information button. Returns {node, panel, set(value)}: put panel below the line with node. */
export function variantPicker(value, onChange) {
  const seg = segmented('Version', VARIANTS, value, onChange);
  const info = infoButton(VARIANT_INFO);
  return {
    node: h('div', { class: 'tpl-variant' }, seg.node, info.button),
    panel: info.panel,
    set(next) {
      seg.value = next;
    },
  };
}

export function tickRow(info, checked, onChange) {
  const about = infoButton(info);
  const input = h('input', { type: 'checkbox', checked });
  input.addEventListener('change', () => onChange(input.checked));
  return h('div', { class: 'info-toggle' },
    h('div', { class: 'info-head' }, h('label', { class: 'toggle-row' }, input, h('span', { class: 'toggle-text' }, h('span', { class: 'toggle-title', text: info.name }))), about.button),
    about.panel);
}

/** A list of all teams under the names of their groups. none: the text of the first, empty choice. */
export function templateSelect({ groups, teams }, { none = 'Choose a team', value = '' } = {}) {
  const select = h('select', { class: 'tpl-select' }, h('option', { value: '', text: none }),
    groupTeams(groups, teams.map((team) => ({ team }))).map((group) => h('optgroup', { label: group.label },
      group.items.map(({ team }) => h('option', { value: team.id, text: team.name })))));
  select.value = value;
  return select;
}
