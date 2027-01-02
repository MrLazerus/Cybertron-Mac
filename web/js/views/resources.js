// Resources: what a program may reach (SPEC §5 "Resources"), including MCP servers.
//
// One editor serves both lists: a program's own (Resources tab, PUT /api/programs/{id}/resources)
// and the shared one (Settings › Shared resources, PUT /api/resources/shared). The list is
// edited locally and saved as a whole. Secret values (env, MCP headers, MCP env) are
// write-only: the server returns "" plus the names; "" on save keeps the stored value.

import { api, listOf, unwrap, errorText } from '../api.js';
import { add, h, button, icon, clear, replace, busy, ago, debounce } from '../dom.js';
import { getProgram, programList, scope } from '../store.js';
import { confirmDialog, toast, toastError } from '../modal.js';
import { segmented } from '../forms.js';
import { featureToggle, withInfo } from '../feature-toggle.js';
import { SWITCH_INFO } from '../switch-texts.js';
import { isOn } from '../gpu-texts.js';
import { audienceChip, editAudience, LATER_HINT, normalizeAudience } from '../audience.js';
import {
  KINDS, kindLabel, toDraft, toPayload, validateDrafts, mcpState, mcpFacts, MCP_STATUS_LABEL,
  TIMEOUT_MIN, TIMEOUT_MAX, pickTestProgram, keepTestPrograms, localPortRisk, reenter,
} from '../resource-model.js';

import { keepSwitch } from './secrets.js';

const LOCATION_HINT = {
  url: 'https://intranet.example.com/wiki',
  ssh: 'deploy@build01.example.com',
  smb: 'smb://nas/builds',
  api: 'https://api.example.com/v2',
  database: 'postgres://db.example.com:5432/app',
  note: '(optional)',
};
const STORED_HINT = '•••••••• stored — leave blank to keep';
const REENTER_HINT = 'enter it again';

/** What the server sent, without the parts that change on their own (connection state). */
function signature(resources) {
  return JSON.stringify(resources.map((r) => {
    if (!r.mcp) return r;
    const { status, last_error, fetched_at, server, tools, tool_count, changed_tools, dropped_tools, slug, ...config } = r.mcp;
    return { ...r, mcp: config };
  }));
}

/** Badge, transport, tool count and status light of an MCP server. */
function mcpSummary(draft) {
  const facts = mcpFacts(draft);
  const changed = draft.state.changed.length;
  return [
    h('span', { class: 'badge badge-mcp', text: 'MCP' }),
    h('span', { class: 'mcp-fact', text: facts.transport }),
    h('span', { class: 'mcp-fact', text: facts.tools }),
    h('span', { class: ['mcp-status', `ms-${facts.status}`], title: draft.state.lastError || null },
      h('span', { class: 'dot' }), h('span', { text: MCP_STATUS_LABEL[facts.status] })),
    changed ? h('span', { class: 'badge badge-changed', title: `${CHANGED_HINT} ${NEW_HINT}`, text: `${changed} tool${changed === 1 ? '' : 's'} to accept` }) : null,
  ];
}

const CHANGED_HINT = 'The server now describes this tool differently from when it was accepted. Programs do not get it, and its "always allow" was removed, until you accept the new definition.';
const NEW_HINT = 'The server did not list this tool before. Programs do not get it until you accept it.';

/** The input schema of a changed tool, folded away: part of what is accepted. */
function schemaDetails(tool) {
  if (!tool.input_schema) return null;
  return h('details', { class: 'tool-schema' },
    h('summary', { text: 'Input schema' }),
    h('pre', { class: 'mono', text: JSON.stringify(tool.input_schema, null, 2) }));
}

/** The programs a shared resource may be tested as: those it is shared with. */
function eligiblePrograms(draft) {
  const ids = normalizeAudience(draft.audience);
  const programs = programList();
  return ids === null ? programs : programs.filter((b) => ids.includes(b.id));
}

function toggleRow(input, title, hint, info) {
  return withInfo(h('label', { class: 'toggle-row' },
    h('span', { class: 'switch' }, input, h('span', { class: 'switch-track' })),
    h('span', { class: 'toggle-text' }, h('span', { class: 'toggle-title', text: title }), hint ? h('span', { class: 'hint', text: hint }) : null)), title, info);
}

/**
 * The resource list editor.
 * options:
 *   programId      the program whose list this is, or null for the shared list
 *   listUrl    GET/PUT path of the list
 *   testUrl    (resourceId, programId | null) → POST path of the MCP test route
 *   acceptUrl  (resourceId) → POST path that accepts changed MCP tool definitions
 *   title, hint, emptyText   texts of the section
 *   lead       node(s) shown above the section (the Access card)
 *   openSettings(tab)        opens the global settings (for the read-only Shared group)
 * Returns {canLeave(), destroy()}.
 */
export function mountResourceEditor(container, options) {
  const { programId = null, listUrl, testUrl, acceptUrl, title, hint, emptyText, lead = null, openSettings = null } = options;
  const isShared = programId == null;
  const subs = scope();
  let drafts = [];
  let shared = []; // read-only drafts of the shared list (program view only)
  let loadedSig = '';
  let dirty = false;
  let destroyed = false;
  let inFlight = 0; // saves and tests under way: live refreshes wait for them
  let refreshWanted = false;
  const cards = new Map(); // draft.key → {refreshState()}

  const listEl = h('div', { class: 'resource-list' });
  const sharedEl = isShared ? null : h('div', { class: 'shared-group' });
  const saveBtn = button(isShared ? 'Save shared resources' : 'Save resources', { icon: 'check', cls: 'primary', onClick: () => save() });
  const addBtn = button('Add resource', { icon: 'plus', onClick: () => addResource() });
  const dirtyNote = h('span', { class: 'hint dirty-note', text: 'Unsaved changes', hidden: true });
  const root = h('section', { class: 'resources scroll-view' },
    h('div', { class: 'view-inner' },
      lead,
      h('div', { class: 'section-head' },
        h('div', null, h('h2', { text: title }), h('p', { class: 'hint', text: hint })),
        h('div', { class: 'section-actions' }, dirtyNote, addBtn, saveBtn)),
      listEl,
      sharedEl));
  add(container, root);

  function markDirty(value = true) {
    dirty = value;
    dirtyNote.hidden = !dirty;
    saveBtn.disabled = !dirty;
  }

  // --- secret name/value rows (env variables, HTTP headers) ---------------------------------

  function secretBlock(rows, { label, addLabel, hintText = '', namePlaceholder, valuePlaceholder = 'secret value', upper = false, what, again = () => [], onReady = () => {} }) {
    const list = h('div', { class: 'env-list' });
    const values = new Map(); // entry → its input
    const placeholder = (entry) => (!entry.stored ? valuePlaceholder : again().includes(entry) ? REENTER_HINT : STORED_HINT);
    function row(entry) {
      const nameInput = h('input', {
        type: 'text', class: upper ? 'env-name' : 'secret-name', value: entry.name, placeholder: namePlaceholder, spellcheck: false,
        autocomplete: 'off', 'aria-label': `${what} name`, readOnly: entry.stored,
        onInput: (e) => {
          if (upper) {
            const start = e.currentTarget.selectionStart;
            e.currentTarget.value = e.currentTarget.value.toUpperCase().replace(/[^A-Z0-9_]/g, '_');
            e.currentTarget.setSelectionRange(start, start);
          }
          entry.name = e.currentTarget.value.trim();
          markDirty();
        },
      });
      const valueInput = h('input', {
        type: 'password', class: 'env-value', value: entry.value, spellcheck: false, autocomplete: 'new-password',
        placeholder: placeholder(entry), 'aria-label': `Value of ${entry.name || what.toLowerCase()}`,
        onInput: (e) => {
          entry.value = e.currentTarget.value;
          markDirty();
        },
      });
      values.set(entry, valueInput);
      const node = h('div', { class: 'env-row' }, icon('key'), nameInput, valueInput,
        button(`Remove ${what.toLowerCase()}`, { icon: 'close', iconOnly: true, cls: 'ghost small', onClick: () => {
          rows.splice(rows.indexOf(entry), 1);
          node.remove();
          markDirty();
        } }));
      return node;
    }
    add(list, rows.map(row));
    onReady(() => values.forEach((input, entry) => {
      input.placeholder = placeholder(entry);
    }));
    return h('div', { class: 'env-block' },
      h('div', { class: 'env-head' },
        h('span', { class: 'label', text: label }),
        button(addLabel, { icon: 'plus', cls: 'ghost small', onClick: () => {
          const entry = { name: '', value: '', stored: false };
          rows.push(entry);
          const node = row(entry);
          add(list, node);
          node.querySelector('input').focus();
          markDirty();
        } })),
      hintText ? h('p', { class: 'hint', text: hintText }) : null,
      list);
  }

  // --- one resource ---------------------------------------------------------------------------

  const field = (label, control, cls = '', hintText = '') => h('label', { class: ['field', cls] },
    h('span', { class: 'label', text: label }), control, hintText ? h('span', { class: 'hint', text: hintText }) : null);
  const bind = (draftPart, key) => (e) => {
    draftPart[key] = e.currentTarget.value;
    markDirty();
  };

  /** Connection result, last error and the server's tools with their on/off switches. */
  function stateBox(draft, refreshHead) {
    const box = h('div', { class: 'mcp-state' });
    function render() {
      clear(box);
      const { state } = draft;
      const serverText = state.server
        ? [state.server.name, state.server.version].filter(Boolean).join(' ') + (state.server.protocol ? ` · protocol ${state.server.protocol}` : '')
        : '';
      // A shared command server runs once per program; what is shown is one program's instance.
      const asProgram = isShared && draft.mcp.transport === 'stdio' && state.stateProgram != null ? getProgram(state.stateProgram) : null;
      const asText = asProgram ? ` · as run by ${asProgram.name}` : '';
      if (draft.testing) {
        add(box, h('div', { class: 'test-result is-busy', role: 'status' }, h('div', { class: 'spinner small' }), h('span', { text: 'Connecting to the server…' })));
      } else if (draft.lastTest) {
        const { ok, error } = draft.lastTest;
        add(box, h('div', { class: ['test-result', ok ? 'is-ok' : 'is-error'], role: 'status' }, icon(ok ? 'check' : 'warn'),
          h('div', null,
            h('p', { class: 'test-title', text: ok ? `Connected${serverText ? ` to ${serverText}` : ''}` : 'Connection failed' }),
            ok ? h('p', { class: 'test-detail', text: `${state.tools.length} tool${state.tools.length === 1 ? '' : 's'} found.` })
              : h('p', { class: 'test-detail', text: error || 'The server could not be reached.' }))));
      } else if (state.status === 'error') {
        add(box, h('div', { class: 'test-result is-error' }, icon('warn'),
          h('div', null, h('p', { class: 'test-title', text: `Last error${asText}` }), h('p', { class: 'test-detail', text: state.lastError }))));
      } else if (serverText) {
        add(box, h('p', { class: 'hint', text: `${serverText}${state.fetchedAt ? ` · tools read ${ago(state.fetchedAt)}` : ''}${asText}` }));
      } else if (!state.tools.length) {
        add(box, h('p', { class: 'hint', text: 'Not tested yet. Test connection saves the list, connects to the server and shows its tools.' }));
      }
      if (!state.tools.length) return;
      add(box,
        h('div', { class: 'env-head' },
          h('span', { class: 'label', text: 'Tools' }),
          h('span', { class: 'hint', text: 'Switch off the ones programs should not get.' })),
        h('ul', { class: 'tool-list' }, state.tools.map((tool) => {
          const input = h('input', { type: 'checkbox', checked: !draft.mcp.disabled.has(tool.name), 'aria-label': `Offer ${tool.name}` });
          input.addEventListener('change', () => {
            if (input.checked) draft.mcp.disabled.delete(tool.name);
            else draft.mcp.disabled.add(tool.name);
            markDirty();
            refreshHead();
          });
          return h('li', null, withInfo(h('label', { class: 'tool-row' },
            h('span', { class: 'switch' }, input, h('span', { class: 'switch-track' })),
            h('span', { class: 'tool-text' },
              h('span', { class: 'tool-id mono', text: tool.name, title: tool.exposed_as ? `Programs call it ${tool.exposed_as}` : null }),
              tool.description ? h('span', { class: 'tool-desc', text: tool.description, title: tool.description }) : null,
              tool.note ? h('span', { class: 'hint', text: tool.note }) : null,
              tool.changed ? changedTool(draft, tool) : null)), tool.name, SWITCH_INFO.mcpTool));
        })),
        state.dropped ? h('p', { class: 'hint', text: `${state.dropped} more tool${state.dropped === 1 ? ' was' : 's were'} left out: a server may offer at most 64.` }) : null);
    }
    render();
    return { node: box, render };
  }

  /** Badge, input schema and Accept button of a tool whose definition is not accepted yet. */
  function changedTool(draft, tool) {
    return h('span', { class: 'tool-changed' },
      h('span', { class: 'badge badge-changed', title: tool.new ? NEW_HINT : CHANGED_HINT, text: tool.new ? 'New tool' : 'Definition changed' }),
      acceptButton(draft, tool, tool.new ? 'Accept tool' : 'Accept new definition'),
      schemaDetails(tool));
  }

  /**
   * Accept the definition of a changed tool exactly as shown: its digest goes along, and the
   * server refuses (409) if the definition changed again since this page was loaded.
   */
  function acceptButton(draft, tool, label) {
    const btn = button(label, { icon: 'check', cls: 'ghost small', title: 'Read the description and the input schema first: they are what programs will be told about the tool' });
    btn.addEventListener('click', async (e) => {
      e.preventDefault();
      if (draft.id == null || !acceptUrl || !tool.digest) return;
      inFlight += 1;
      try {
        const res = await busy(btn, () => api.post(acceptUrl(draft.id), { digests: { [tool.name]: tool.digest } }));
        if (res.resource && res.resource.mcp) draft.state = mcpState(res.resource.mcp);
        toast(`${draft.name}: ${tool.name} accepted.`, { kind: 'ok' });
      } catch (err) {
        toastError(err, 'Could not accept the new definition');
      } finally {
        settle();
      }
      cards.get(draft.key)?.refreshState();
      refresh();
    });
    return btn;
  }

  function mcpBlock(draft, rerender, refreshHead) {
    const m = draft.mcp;
    const transport = segmented('Transport', [
      ['http', 'HTTP', 'Streamable HTTP: Cybertron connects to a URL'],
      ['stdio', 'Command', 'A program started on the grid VM that speaks MCP on stdin/stdout'],
    ], m.transport, (value) => {
      m.transport = value;
      markDirty();
      rerender();
    });
    const enabled = h('input', { type: 'checkbox', checked: m.enabled });
    enabled.addEventListener('change', () => {
      m.enabled = enabled.checked;
      markDirty();
      refreshHead();
    });
    const timeout = h('input', { type: 'number', min: TIMEOUT_MIN, max: TIMEOUT_MAX, step: 1, value: m.timeout, onInput: bind(m, 'timeout') });

    let connection;
    if (m.transport === 'http') {
      const verify = h('input', { type: 'checkbox', checked: m.verifyTls });
      verify.addEventListener('change', () => {
        m.verifyTls = verify.checked;
        markDirty();
      });
      const portWarning = h('p', {
        class: 'hint port-warning', role: 'note', hidden: !localPortRisk(m.url),
        text: 'This is a local port of 1024 or above. Any program on the VM can listen on such a port while your server is not running, and would then receive the secret headers. Keep the server running permanently (a service started before the programs) or give it a port below 1024.',
      });
      const urlInput = h('input', { type: 'url', class: 'mono', value: m.url, placeholder: 'https://mcp.example.com/mcp', spellcheck: false, onInput: bind(m, 'url') });
      urlInput.addEventListener('input', () => {
        portWarning.hidden = !localPortRisk(urlInput.value);
      });
      connection = [
        field('Server URL', urlInput,
          '', 'The Streamable HTTP endpoint. Cybertron itself connects to it from the grid VM, so programs never see the address or the headers, and the server also works for programs with Internet off.'),
        portWarning,
        secretBlock(m.headers, {
          label: 'Secret headers', addLabel: 'Add header', what: 'Header', namePlaceholder: 'Authorization', valuePlaceholder: 'Bearer …',
          hintText: 'Sent with every request to this server, for example an API key. Stored on the grid VM only; after you change the server address, enter the values again.',
        }),
        toggleRow(verify, 'Verify TLS certificates', 'Disable only for a trusted server with a self-signed certificate.', SWITCH_INFO.verifyTls),
      ];
    } else {
      connection = [
        h('div', { class: 'resource-grid' },
          field('Command', h('input', { type: 'text', class: 'mono', value: m.command, placeholder: 'npx', spellcheck: false, autocomplete: 'off', onInput: bind(m, 'command') })),
          field('Working folder', h('input', { type: 'text', class: 'mono', value: m.cwd, placeholder: '(home folder)', spellcheck: false, autocomplete: 'off', onInput: bind(m, 'cwd') })),
          field('Arguments — one per line', h('textarea', { rows: 3, class: 'mono', value: m.args, spellcheck: false, placeholder: '-y\n@modelcontextprotocol/server-filesystem\n/home/program/projects', onInput: bind(m, 'args') }),
            'span-2', 'No shell is involved: every line is passed as one argument, exactly as written.')),
        h('p', { class: 'hint' },
          isShared ? 'The command runs on the grid VM once per program, as that program\'s Linux user. ' : 'The command runs on the grid VM as this program\'s Linux user. ',
          'Servers started with npx or uvx need Node.js or uv installed on the VM.'),
        secretBlock(m.env, {
          label: 'Environment variables for the command', addLabel: 'Add variable', what: 'Variable', namePlaceholder: 'API_TOKEN', upper: true,
          hintText: `These values are handed to the command, which runs as the program's user: ${isShared ? 'every program it is shared with' : 'this program'} can read them. For a secret programs must not see, use an HTTP server.`,
        }),
      ];
    }

    const testBtn = button('Test connection', { icon: 'bolt', cls: 'warn', title: 'Save the list, connect to the server and list its tools' });
    testBtn.addEventListener('click', () => test(draft));
    let picker = null;
    if (isShared && m.transport === 'stdio') {
      // The choice is this card's own: every shared command server has its own picker.
      const programs = eligiblePrograms(draft);
      draft.testProgram = pickTestProgram(draft, programs);
      const select = h('select', { 'aria-label': 'Program to test with', disabled: !programs.length },
        programs.length ? programs.map((b) => h('option', { value: String(b.id), text: b.name, selected: b.id === draft.testProgram }))
          : h('option', { value: '', text: programList().length ? 'Shared with no program' : 'No programs yet' }));
      select.addEventListener('change', () => {
        draft.testProgram = select.value ? Number(select.value) : null;
      });
      picker = h('label', { class: 'field test-program' }, h('span', { class: 'label', text: 'Test as program' }), select);
      testBtn.disabled = !programs.length;
    }
    const state = stateBox(draft, refreshHead);
    const node = h('div', { class: 'mcp-block' },
      h('div', { class: 'mcp-row' },
        h('div', { class: 'field' }, h('span', { class: 'label', text: 'Connection' }), transport.node),
        toggleRow(enabled, 'Enabled', 'Off: programs do not get this server\'s tools.', SWITCH_INFO.mcpEnabled)),
      connection,
      h('div', { class: 'mcp-row' },
        field('Timeout per call (seconds)', timeout, 'narrow'),
        h('div', { class: 'mcp-test' }, picker, testBtn)),
      state.node);
    return { node, refreshState: state.render };
  }

  /** Settings › Shared resources: who this resource is shared with. A stored resource saves
   *  the choice at once (PUT …/audience); a new one keeps it until the list is saved. */
  function audienceRow(draft) {
    const chip = audienceChip(draft.audience, async () => {
      const stored = draft.id != null;
      const saved = await editAudience({
        itemName: draft.name.trim() || 'New resource',
        audience: draft.audience,
        save: async (audience) => {
          if (!stored) return;
          inFlight += 1;
          try {
            const res = await api.put(`/api/resources/shared/${draft.id}/audience`, { audience });
            for (const warning of listOf(res, 'warnings')) toast(String(warning), { kind: 'error', timeout: 9000 });
          } finally {
            settle();
          }
        },
      });
      if (saved === undefined || destroyed) return;
      draft.audience = saved;
      if (!stored) markDirty();
      else toast(`${draft.name}: sharing saved.`, { kind: 'ok' });
      render();
    });
    return h('div', { class: 'audience-row' },
      h('span', { class: 'label', text: 'Shared with' }), chip,
      h('span', { class: 'hint', text: draft.id == null ? `Saved with the list. ${LATER_HINT}` : LATER_HINT }));
  }

  function card(draft) {
    const node = h('article', { class: 'card resource-card', dataset: { key: draft.key } });
    let view = { refreshState() {} };

    function fill() {
      const isMcp = draft.kind === 'mcp';
      const head = isMcp ? h('header', { class: 'resource-head' }) : null;
      const refreshHead = () => {
        if (head) replace(head, mcpSummary(draft));
      };
      refreshHead();
      const location = h('input', {
        type: 'text', value: draft.location, placeholder: LOCATION_HINT[draft.kind] || '', spellcheck: false, onInput: bind(draft, 'location'),
      });
      let refreshHints = () => {};
      const keep = isMcp ? null : keepSwitch(draft, () => {
        markDirty();
        refreshHints();
      }, { hold, current: () => !destroyed && drafts.includes(draft) });
      location.addEventListener('input', () => {
        keep?.refresh();
        refreshHints();
      });
      const mcp = isMcp ? mcpBlock(draft, fill, refreshHead) : null;
      view = { refreshState() {
        refreshHead();
        if (mcp) mcp.refreshState();
      } };
      replace(node,
        head,
        isShared ? audienceRow(draft) : null,
        h('div', { class: 'resource-grid' },
          field('Name', h('input', { type: 'text', value: draft.name, placeholder: isMcp ? 'GitHub' : 'Build NAS', maxLength: 80, onInput: bind(draft, 'name') })),
          field('Kind', h('select', {
            onChange: (e) => {
              draft.kind = e.currentTarget.value;
              markDirty();
              fill();
            },
          }, KINDS.map(([value, label]) => h('option', { value, text: label, selected: value === draft.kind })))),
          isMcp ? null : field('Location', location, 'span-2'),
          field(isMcp ? 'Notes — what the server is for and when to use it' : 'Notes — how and when to use it', h('textarea', {
            rows: 2, value: draft.notes, onInput: bind(draft, 'notes'),
            placeholder: isMcp ? 'Issue tracker of the platform team. Read freely; ask before creating issues.' : 'Nightly builds land in /builds/nightly. Read-only; never delete.',
          }), 'span-2')),
        mcp ? mcp.node : null,
        // An MCP server keeps its secrets in its own headers / variables; the shell variables
        // of a resource only show for one that already has some.
        !isMcp || draft.env.length ? secretBlock(draft.env, {
          label: 'Secret environment variables', addLabel: 'Add variable', what: 'Variable', namePlaceholder: 'NAS_PASSWORD', upper: true,
          hintText: isMcp ? 'Set in the shell of the program, like those of any resource.' : '',
          again: () => reenter(draft),
          onReady: (refreshAll) => {
            refreshHints = refreshAll;
          },
        }) : null,
        keep ? keep.node : null,
        h('div', { class: 'card-actions' },
          button('Remove resource', { icon: 'trash', cls: 'ghost danger small', onClick: () => {
            drafts = drafts.filter((d) => d !== draft);
            markDirty();
            render();
          } })));
    }

    fill();
    cards.set(draft.key, { refreshState: () => view.refreshState() });
    return node;
  }

  // --- the read-only Shared group of a program ----------------------------------------------

  function sharedRow(draft) {
    const isMcp = draft.kind === 'mcp';
    const target = isMcp ? '' : draft.location;
    let testBtn = null;
    if (isMcp && draft.mcp.enabled) {
      testBtn = button('Test', { icon: 'bolt', cls: 'ghost small', title: 'Connect to this server as this program' });
      testBtn.addEventListener('click', async () => {
        inFlight += 1;
        try {
          const res = await busy(testBtn, () => api.post(testUrl(draft.id, programId)));
          if (res.ok) toast(`${draft.name}: connected, ${listOf(res, 'tools').length} tools.`, { kind: 'ok' });
          else toast(`${draft.name}: ${res.error || 'connection failed'}`, { kind: 'error' });
        } catch (err) {
          toastError(err, 'Test failed');
        } finally {
          settle();
        }
        refresh();
      });
    }
    return h('li', { class: 'shared-row' },
      h('div', { class: 'shared-main' },
        h('span', { class: 'shared-name', text: draft.name }),
        h('span', { class: 'badge badge-shared', text: 'Shared' }),
        isMcp ? mcpSummary(draft) : h('span', { class: 'badge', text: kindLabel(draft.kind) }),
        draft.env.length ? h('span', { class: 'mcp-fact', text: `${draft.env.length} variable${draft.env.length === 1 ? '' : 's'}${draft.keep ? ', kept from the program' : ''}` }) : null),
      target ? h('div', { class: 'shared-target mono', text: target }) : null,
      draft.notes ? h('div', { class: 'shared-notes', text: draft.notes }) : null,
      testBtn ? h('div', { class: 'shared-act' }, testBtn) : null,
      changedList(draft));
  }

  /** The tools of a read-only (shared) server that wait to be accepted, each in full. */
  function changedList(draft) {
    const pending = draft.state.tools.filter((t) => t.changed);
    if (!pending.length) return null;
    return h('ul', { class: 'tool-list shared-changed' }, pending.map((tool) => h('li', null,
      h('span', { class: 'tool-text' },
        h('span', { class: 'tool-id mono', text: tool.name }),
        tool.description ? h('span', { class: 'tool-desc', text: tool.description }) : null,
        changedTool(draft, tool)))));
  }

  function renderShared() {
    if (!sharedEl) return;
    replace(sharedEl,
      h('div', { class: 'section-head' },
        h('div', null, h('h2', { text: 'Shared' }),
          h('p', { class: 'hint', text: 'Shared resources this program gets. They are edited in Settings, where each one is shared with every program or with chosen ones; a variable this program sets itself wins over a shared one of the same name.' })),
        openSettings ? h('div', { class: 'section-actions' },
          button('Edit in Settings', { icon: 'settings', cls: 'ghost', onClick: () => openSettings('shared-resources') })) : null),
      shared.length ? h('ul', { class: 'shared-list card' }, shared.map(sharedRow))
        : h('p', { class: 'hint', text: 'No shared resources are shared with this program.' }));
  }

  // --- list -----------------------------------------------------------------------------------

  function render() {
    clear(listEl);
    cards.clear();
    if (!drafts.length) {
      add(listEl, h('div', { class: 'state-block' }, icon('link', 'big'),
        h('h2', { text: 'No resources yet' }),
        h('p', { class: 'muted', text: emptyText }),
        button('Add the first resource', { icon: 'plus', cls: 'primary', onClick: () => addResource() })));
      return;
    }
    for (const draft of drafts) add(listEl, card(draft));
  }

  function addResource() {
    const draft = toDraft({});
    drafts.push(draft);
    markDirty();
    render();
    listEl.querySelector(`[data-key="${draft.key}"] input`)?.focus();
  }

  function adopt(res) {
    const own = listOf(res, 'resources');
    drafts = keepTestPrograms(drafts, own.map(toDraft));
    loadedSig = signature(own);
    if (!isShared && Array.isArray(res.shared)) shared = res.shared.map(toDraft);
    markDirty(false);
    render();
    renderShared();
  }

  function settle() {
    inFlight = Math.max(0, inFlight - 1);
    if (!inFlight && refreshWanted) refresh();
  }

  /** While the user is asked something about a draft, the list is not replaced by a fresh one. */
  async function hold(work) {
    inFlight += 1;
    try {
      await work();
    } finally {
      settle();
    }
  }

  /** Save the list. Returns true when it was stored. */
  async function save({ quiet = false } = {}) {
    const problem = validateDrafts(drafts);
    if (problem) {
      toast(problem, { kind: 'error' });
      return false;
    }
    const programs = programList();
    const resources = drafts.map((d) => toPayload(d, { shared: isShared, programs }));
    inFlight += 1;
    try {
      const res = await busy(saveBtn, () => api.put(listUrl, { resources }));
      if (destroyed) return false;
      adopt(res);
      for (const warning of listOf(res, 'warnings')) toast(String(warning), { kind: 'error', timeout: 9000 });
      if (!quiet) toast(isShared ? 'Shared resources saved.' : 'Resources saved.', { kind: 'ok' });
      return true;
    } catch (err) {
      toastError(err, 'Save failed');
      saveBtn.disabled = !dirty;
      return false;
    } finally {
      settle();
    }
  }

  /** Test connection: store the list if it changed, then let the server connect. */
  async function test(draft) {
    if (inFlight) return;
    let target = draft;
    if (dirty || draft.id == null) {
      const index = drafts.indexOf(draft);
      const name = draft.name.trim();
      if (!(await save({ quiet: true })) || destroyed) return;
      target = drafts[index] && drafts[index].name === name ? drafts[index] : drafts.find((d) => d.name === name && d.kind === 'mcp');
      if (!target || target.id == null) return;
    }
    const stdio = target.mcp.transport === 'stdio';
    const testProgram = isShared && stdio ? pickTestProgram(target, eligiblePrograms(target)) : null;
    if (isShared && stdio && testProgram == null) {
      toast(programList().length ? 'This server is shared with no program: a command server is tested as one of the programs it is shared with.'
        : 'Create a program first: a command server is tested as one of them.', { kind: 'info' });
      return;
    }
    const show = () => cards.get(target.key)?.refreshState();
    inFlight += 1;
    target.testing = true;
    target.lastTest = null;
    show();
    try {
      const res = await api.post(testUrl(target.id, isShared ? testProgram : programId));
      if (res.resource && res.resource.mcp) target.state = mcpState(res.resource.mcp);
      target.lastTest = { ok: Boolean(res.ok), error: res.error || '' };
    } catch (err) {
      target.lastTest = { ok: false, error: errorText(err) };
    } finally {
      target.testing = false;
      if (!destroyed) show();
      settle();
    }
  }

  async function load() {
    replace(listEl, h('div', { class: 'state-block' }, h('div', { class: 'spinner' }), h('p', { class: 'empty', text: 'Loading resources…' })));
    try {
      const res = await api.get(listUrl);
      if (destroyed) return;
      adopt(res);
    } catch (err) {
      if (destroyed) return;
      replace(listEl, h('div', { class: 'state-block is-error' }, icon('warn', 'big'),
        h('p', { class: 'error-text', text: errorText(err) }),
        button('Retry', { icon: 'restart', onClick: load })));
    }
  }

  /**
   * The server says a list changed (saved elsewhere, or an MCP server's tools or error
   * changed during a run). Unsaved edits are never thrown away: then only the connection
   * state of the servers is updated.
   */
  async function refresh() {
    if (destroyed) return;
    if (inFlight) {
      refreshWanted = true;
      return;
    }
    refreshWanted = false;
    let res;
    try {
      res = await api.get(listUrl);
    } catch {
      return; // the next event or a reload will catch up
    }
    if (destroyed) return;
    if (inFlight) { // something began while it was loading
      refreshWanted = true;
      return;
    }
    const own = listOf(res, 'resources');
    if (!isShared && Array.isArray(res.shared)) {
      shared = res.shared.map(toDraft);
      renderShared();
    }
    if (!dirty && signature(own) !== loadedSig) {
      adopt(res);
      return;
    }
    const byId = new Map(own.map((r) => [r.id, r]));
    for (const draft of drafts) {
      const fresh = draft.id == null ? null : byId.get(draft.id);
      // The audience of a stored resource is not part of the unsaved edits: take the server's.
      if (fresh && isShared && JSON.stringify(normalizeAudience(fresh.audience)) !== JSON.stringify(normalizeAudience(draft.audience))) {
        draft.audience = normalizeAudience(fresh.audience);
        const chipNode = listEl.querySelector(`[data-key="${draft.key}"] .audience-row`);
        if (chipNode) chipNode.replaceWith(audienceRow(draft));
      }
      if (!fresh || !fresh.mcp || draft.kind !== 'mcp') continue;
      draft.state = mcpState(fresh.mcp);
      cards.get(draft.key)?.refreshState();
    }
  }
  const refreshSoon = debounce(refresh, 200);

  subs.on('resources', ({ program_id: changed }) => {
    if (changed === programId || (changed == null && !isShared)) refreshSoon();
  });
  subs.on('resync', refreshSoon);
  if (isShared) {
    // The "test as program" picker lists the programs.
    subs.on('programs', () => {
      if (!dirty && !inFlight && drafts.some((d) => d.kind === 'mcp' && d.mcp.transport === 'stdio')) render();
    });
  }
  const beforeUnload = (e) => {
    if (dirty) {
      e.preventDefault();
      e.returnValue = '';
    }
  };
  window.addEventListener('beforeunload', beforeUnload);

  markDirty(false);
  load();

  return {
    canLeave() {
      if (!dirty) return true;
      return confirmDialog({
        title: 'Unsaved changes',
        message: `Discard your changes to the ${isShared ? 'shared resources' : 'resource list'}?`,
        confirmLabel: 'Discard',
        cancelLabel: 'Keep editing',
        danger: true,
      });
    },
    destroy() {
      destroyed = true;
      subs.dispose();
      window.removeEventListener('beforeunload', beforeUnload);
      root.remove();
    },
  };
}

/** Settings › Shared resources: resources shared with every program or with chosen ones. */
export function mountSharedResources(container) {
  return mountResourceEditor(container, {
    programId: null,
    listUrl: '/api/resources/shared',
    testUrl: (rid, program) => (program == null ? `/api/resources/shared/${rid}/mcp/test` : `/api/resources/shared/${rid}/mcp/test?program=${program}`),
    acceptUrl: (rid) => `/api/resources/shared/${rid}/mcp/accept`,
    title: 'Shared resources',
    hint: 'Systems and MCP servers several programs should know about. Each one is shared with every program or only with the programs chosen under "Shared with"; programs outside that list do not see it, its secret variables or its tools. Names, locations and notes go into the prompt of each program it is shared with; secret variables are set in their shells, unless they are kept from the programs (a program\'s own resource wins on the same name). HTTP MCP servers are contacted by Cybertron itself, so they also work for programs with Internet off.',
    emptyText: 'Add what all programs share: the company wiki, a common file share, an MCP server everyone may use.',
  });
}

/** Resources tab of a program: access switches, its own resources, the shared ones. */
export function mountResources(container, programId, ctx = null) {
  const subs = scope();
  const id = Number(programId);

  const internet = h('input', { type: 'checkbox', 'aria-describedby': 'net-hint' });
  const sudo = h('input', { type: 'checkbox', 'aria-describedby': 'sudo-hint' });
  const lanList = h('ul', { class: 'lan-list' });
  const lanInput = h('input', {
    type: 'text', class: 'mono', placeholder: '192.168.1.20:8080', spellcheck: false, autocomplete: 'off',
    'aria-label': 'Local address to allow', 'aria-describedby': 'lan-hint lan-format',
  });
  const lanAdd = button('Allow', { icon: 'plus', cls: 'small' });
  const lanOff = h('p', { class: 'hint lan-off', text: 'Internet access is off, so this list has no effect: the program reaches nothing outside its own machine.', hidden: true });
  const restarts = h('p', { class: 'hint', hidden: true, text: 'This program asks before anything leaves Cybertron. If it is cut off now and you open one of these, its desktop restarts and the work it is doing right now ends.' });
  const access = h('div', { class: 'card access-card' },
    h('h2', { text: 'Access' }),
    restarts,
    withInfo(h('label', { class: 'toggle-row' },
      h('span', { class: 'switch' }, internet, h('span', { class: 'switch-track' })),
      h('span', { class: 'toggle-text' }, h('span', { class: 'toggle-title', text: 'Internet access' }),
        h('span', { class: 'hint', id: 'net-hint', text: 'Off: the firewall confines this program to its own machine. It cannot browse or download. HTTP MCP servers (its own and shared ones) still work, because Cybertron contacts them.' }))), 'Internet access', SWITCH_INFO.internet),
    h('div', { class: 'lan-block' },
      h('span', { class: 'toggle-text' }, h('span', { class: 'toggle-title', text: 'Local network access' }),
        h('span', { class: 'hint', id: 'lan-hint', text: 'Programs cannot reach devices on your home or office network. Add an address here to allow one.' })),
      lanList,
      h('div', { class: 'lan-add' }, lanInput, lanAdd),
      h('p', { class: 'hint', id: 'lan-format', text: 'An address, a network or address:port, for example 192.168.1.20, 192.168.1.0/24 or 192.168.1.20:8080 (with a port: only that port). Up to 16 entries.' }),
      lanOff),
    withInfo(h('label', { class: 'toggle-row' },
      h('span', { class: 'switch switch-warn' }, sudo, h('span', { class: 'switch-track' })),
      h('span', { class: 'toggle-text' }, h('span', { class: 'toggle-title', text: 'Sudo (root on the grid VM)' }),
        h('span', { class: 'hint', id: 'sudo-hint', text: 'On: the program can install packages and change the whole VM, including other programs. Leave off unless needed.' }))), 'Sudo', SWITCH_INFO.sudo));

  const sudoLocked = h('p', { class: 'hint', text: 'Sudo is locked on this computer.', hidden: true });
  add(access, sudoLocked);
  let locked = false; // whoever looks after this computer has locked it: it can be taken away, not given
  api.get('/api/features').then((features) => {
    locked = Boolean(features.locks && features.locks.sudo);
    refreshAccess();
  }).catch(() => {}); // the server refuses it in any case

  const editor = mountResourceEditor(container, {
    programId: id,
    listUrl: `/api/programs/${id}/resources`,
    testUrl: (rid) => `/api/programs/${id}/resources/${rid}/mcp/test`,
    acceptUrl: (rid) => `/api/programs/${id}/resources/${rid}/mcp/accept`,
    title: 'Resources',
    hint: 'Systems and MCP servers this program should know about. Names, locations and notes go into its prompt; secrets are environment variables in its shell, unless they are kept from the program, and an MCP server\'s tools become tools of the program.',
    emptyText: 'Add the file shares, hosts, dashboards, APIs and MCP servers this program works with, and tell it how to use them.',
    lead: access,
    openSettings: ctx && ctx.openSettings,
  });

  /** The one PUT of the program's own settings from this view (access switches and the list). */
  const putProgram = (body) => api.put(`/api/programs/${id}`, body);

  // Use GPU: only where this computer can, and never under a lock that keeps it off.
  const gpuSwitch = featureToggle({
    title: 'Use GPU', hint: 'On: the program can ask to train models. Every job asks you first.', info: SWITCH_INFO.gpuTools,
    apply: async (on) => Boolean(unwrap(await putProgram({ host_gpu_tools: on }), 'program')?.host_gpu_tools),
  });
  gpuSwitch.node.hidden = true;
  const gpuNote = h('p', { class: 'hint', hidden: true });
  add(access, gpuSwitch.node, gpuNote);
  let gpu = null; // GET /api/gpu; null: not known, or a server without it
  async function loadGpu() {
    try {
      gpu = await api.get('/api/gpu');
    } catch {
      return; // what is shown stays; the server checks every change in any case
    }
    refreshAccess();
  }
  function renderGpu(program) {
    const silent = Boolean(gpu) && gpu.state === 'unavailable' && Boolean(gpu.connected); // on, but without an answer right now
    const possible = Boolean(gpu) && (gpu.state !== 'unavailable' || silent) && !(gpu.locked && !isOn(gpu));
    gpuSwitch.node.hidden = !possible;
    if (gpuSwitch.input.getAttribute('aria-busy') !== 'true') gpuSwitch.set(program.host_gpu_tools);
    gpuNote.hidden = !gpu || (possible && isOn(gpu));
    gpuNote.textContent = !gpu ? '' : possible && !silent ? 'Use GPU is off in Settings, so this has no effect yet.'
      : `Use GPU: ${gpu.reason || (gpu.locked ? 'It is locked on this computer.' : 'Not available on this device.')}`;
  }
  subs.on('gpu', debounce(loadGpu, 300));
  loadGpu();

  let lanBusy = false;
  function renderLan(program) {
    const entries = Array.isArray(program.local_network) ? program.local_network : [];
    lanOff.hidden = Boolean(program.allow_internet) || !entries.length;
    replace(lanList, entries.length ? entries.map((entry) => h('li', { class: 'lan-row' },
      icon('link'), h('span', { class: 'mono lan-entry', text: entry }),
      button(`Remove ${entry}`, { icon: 'close', iconOnly: true, cls: 'ghost small', disabled: lanBusy,
        onClick: () => saveLan(entries.filter((e) => e !== entry)) })))
      : h('li', { class: 'hint', text: 'No local addresses allowed.' }));
    lanAdd.disabled = lanBusy;
    lanInput.disabled = lanBusy;
  }

  async function saveLan(entries) {
    lanBusy = true;
    const program = getProgram(id);
    if (program) renderLan(program);
    try {
      await putProgram({ local_network: entries });
      return true;
    } catch (err) {
      toastError(err, 'Could not change local network access');
      return false;
    } finally {
      lanBusy = false;
      refreshAccess();
    }
  }

  async function addLan() {
    const value = lanInput.value.trim();
    if (!value) {
      lanInput.focus();
      return;
    }
    const program = getProgram(id);
    const entries = Array.isArray(program?.local_network) ? program.local_network : [];
    if (await saveLan([...entries, ...value.split(/[\s,]+/).filter(Boolean)])) lanInput.value = '';
    lanInput.focus();
  }
  lanAdd.addEventListener('click', addLan);
  lanInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      addLan();
    }
  });

  function refreshAccess() {
    const program = getProgram(id);
    if (!program) return;
    internet.checked = Boolean(program.allow_internet);
    sudo.checked = Boolean(program.allow_sudo);
    sudoLocked.hidden = !locked;
    if (locked) sudo.disabled = !program.allow_sudo;
    restarts.hidden = program.approval_mode !== 'outside';
    renderLan(program);
    renderGpu(program);
  }

  let saving = false;
  async function setAccess(input, field, value) {
    saving = true;
    input.disabled = true;
    try {
      await putProgram({ [field]: value });
    } catch (err) {
      toastError(err, 'Could not change access');
    } finally {
      saving = false;
      input.disabled = false;
      refreshAccess();
    }
  }

  internet.addEventListener('change', () => setAccess(internet, 'allow_internet', internet.checked));
  sudo.addEventListener('change', async () => {
    if (sudo.checked) {
      const program = getProgram(id);
      const yes = await confirmDialog({
        title: 'Grant sudo',
        message: `Give ${program?.name || 'this program'} root on the grid VM?`,
        detail: 'With sudo a program can read and change everything in the VM, including other programs\' files and the firewall. Only grant it for tasks that need to install or administer software.'
          + (gpu && isOn(gpu) ? ' Use GPU is turned off while a program has sudo, and running and waiting jobs end.' : ''),
        confirmLabel: 'Grant sudo',
        danger: true,
      });
      if (!yes) {
        sudo.checked = false;
        return;
      }
    }
    setAccess(sudo, 'allow_sudo', sudo.checked);
  });

  subs.on('program', (program) => {
    if (program.id === id && !saving) refreshAccess();
  });
  refreshAccess();

  return {
    canLeave: () => editor.canLeave(),
    destroy() {
      subs.dispose();
      editor.destroy();
    },
  };
}
