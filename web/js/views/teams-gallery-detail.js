// One ready-made team in the gallery: what it does, its roles, and every instruction text to read and to edit.

import { api, errorText, listOf, withQuery } from '../api.js';
import { h, button, icon, replace } from '../dom.js';
import { MAX_TEXT, countText, fileSections } from '../templates-model.js';
import { fitBadge, pageHead, variantPicker } from './teams-gallery-parts.js';
import { textList, textPanel } from './teams-gallery-text.js';
import { setText } from './teams-parts.js';

const EDIT_NOTE = 'Your version is used for teams you make from now on and for test drives. Programs that exist keep what they have.';

/** gallery: see openTeamGallery. Returns a page: {node, title, actions, focus(), canLeave(), destroy()}. */
export function detailPage(gallery, team) {
  let variant = gallery.variant;
  let files = null;
  let asked = 0;
  let changed = false;

  const count = h('span', { class: 'hint' });
  const fit = h('span');
  const inUse = h('span', { class: 'hint', text: team.in_use ? `In use: ${team.in_use}` : '' });
  const picker = variantPicker(variant, async (next) => {
    // The open text may be one that the other version does not have.
    if (!(await panel.canLeave())) {
      picker.set(variant);
      return;
    }
    variant = next;
    gallery.setVariant(next);
    renderFacts();
    load();
  });
  const head = pageHead(team, { title: team.name, text: team.description, back: () => gallery.home(), backLabel: 'All teams', side: picker.node });

  const list = textList('Instructions of this team', async (item) => {
    if (item.key === panel.key || !(await panel.canLeave())) return;
    open(item);
    panel.focus();
    panel.node.scrollIntoView({ block: 'nearest' });
  });
  const panel = textPanel({
    note: EDIT_NOTE,
    max: MAX_TEXT,
    onChanged(path, text) {
      changed = true;
      files = files.map((f) => (f.path === path ? { ...f, edited: text.edited, default_changed: text.newer } : f));
      renderList();
    },
  });
  const split = h('div', { class: 'tpl-split' }, list.node, panel.node);
  const stage = h('div', { class: 'tpl-stage' });
  const node = h('div', { class: 'tpl-page' }, head.node, picker.panel,
    h('p', { class: 'tpl-facts' }, count, fit, inUse), stage);

  function renderFacts() {
    setText(count, countText(team, variant));
    replace(fit, fitBadge(team.fit?.[variant]));
  }

  const sections = () => fileSections(files, team, variant).map((s) => ({ ...s, items: s.items.map((f) => ({ ...f, key: f.path, newer: f.default_changed })) }));
  const renderList = () => list.render(sections(), panel.key);

  function open(file) {
    panel.open({
      key: file.path,
      title: file.title,
      badges: file.badges,
      load: () => api.get(withQuery('/api/templates/file', { path: file.path })),
      async save(content) {
        const data = await api.put('/api/templates/file', { path: file.path, content });
        return data && 'default' in data ? data : null;
      },
      reset: () => api.post('/api/templates/file/reset', { path: file.path }),
    });
    renderList();
  }

  async function load() {
    const mine = (asked += 1);
    replace(stage, h('div', { class: 'state-block' }, h('div', { class: 'spinner' }), h('p', { class: 'empty', text: 'Loading the roles…' })));
    try {
      const data = await api.get(withQuery(`/api/templates/${encodeURIComponent(team.id)}/files`, { variant }));
      if (mine !== asked) return;
      files = listOf(data, 'files');
      const first = sections()[0]?.items[0];
      if (!first) {
        replace(stage, h('div', { class: 'state-block' }, h('p', { class: 'empty', text: 'This version has no roles' })));
        return;
      }
      replace(stage, split);
      open(first);
    } catch (err) {
      if (mine !== asked) return;
      replace(stage, h('div', { class: 'state-block is-error' }, icon('warn', 'big'), h('p', { class: 'error-text', text: errorText(err) }),
        button('Retry', { icon: 'restart', onClick: load })));
    }
  }

  renderFacts();
  load();
  return {
    node,
    title: 'Add a team',
    actions: [button('Test drive', { icon: 'play', onClick: () => gallery.openTrial(team) }), button('Set up this team', { icon: 'chevron', cls: 'primary', onClick: () => gallery.openSetup(team) })],
    focus: () => head.heading.focus(),
    canLeave: () => panel.canLeave(),
    isDirty: () => panel.isDirty(),
    destroy() {
      asked += 1;
      panel.destroy();
      if (changed) gallery.reload(); // the number of edited texts on the cards
    },
  };
}
