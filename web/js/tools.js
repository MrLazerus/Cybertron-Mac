// Presentation helpers for program tool calls (names from SPEC §3 and §4.7).

import { truncate } from './dom.js';
import { kindLabel } from './teams-model.js';
import { gpuToolLabel, isGpuTool } from './gpu-texts.js';
import { REQUEST_TOOL } from './secrets-model.js';

const str = (value) => (value == null ? '' : String(value));

/** All that can be always allowed for a program that asks before anything leaves (outside.py). */
export const PAGE_TOOLS = ['browser_navigate', 'browser_back', 'browser_tabs'];

/** The tool with which the lead of a team asks the user to approve something that leaves Cybertron. */
export const APPROVAL_CARD = 'approval_card';
const CARD_ROWS = [
  ['action', 'Action'], ['destination', 'Goes to'], ['account', 'Account'], ['cost', 'Cost'], ['when', 'When'],
  ['version', 'Version'], ['content', 'Content', true], ['open_findings', 'Still open', true],
];

/** What such a card says: [{key, label, text, long}], without what the program left out. */
export function cardRows(args) {
  const a = args && typeof args === 'object' ? args : {};
  return CARD_ROWS.filter(([key]) => str(a[key]).trim() !== '')
    .map(([key, label, long]) => ({ key, label, text: str(a[key]), long: Boolean(long) }));
}

/**
 * A tool of an MCP server is called mcp__<server-slug>__<tool> (SPEC §4.7). The slug never
 * contains a double underscore, so the first one after the prefix ends it.
 */
export function mcpTool(name) {
  const match = /^mcp__(.+?)__(.+)$/.exec(str(name));
  return match ? { server: match[1], tool: match[2] } : null;
}

// Tools of the coding agent (the Code tab): icon and name. Their names start with code_ here and in approvals.
const CODE_TOOLS = {
  code_read_file: ['file', 'READ'],
  code_list_files: ['folder', 'LIST'],
  code_find_files: ['search', 'FIND FILES'],
  code_search: ['search', 'SEARCH'],
  code_edit_file: ['edit', 'EDIT'],
  code_write_file: ['edit', 'WRITE'],
  code_run_command: ['terminal', 'COMMAND'],
  code_todo: ['list', 'STEPS'],
  code_explore: ['eye', 'HELPER'],
  code_model_call: ['brain', 'GO ON'],
};

export function toolIcon(name) {
  const tool = str(name);
  if (Object.hasOwn(CODE_TOOLS, tool)) return CODE_TOOLS[tool][0];
  if (tool.startsWith('mcp__')) return 'plug';
  if (tool.startsWith('team_')) return 'team';
  if (tool.startsWith('shell_')) return 'terminal';
  if (tool.startsWith('file_')) return 'file';
  if (tool === 'image_view') return 'image';
  if (tool.split('@')[0] === REQUEST_TOOL) return 'key';
  if (tool.startsWith('browser_')) return 'globe';
  if (tool.startsWith('desktop_')) return 'cursor';
  if (tool.startsWith('brain_') || tool === 'memory_write') return 'brain';
  if (isGpuTool(tool)) return 'chip';
  if (tool === 'ask_user') return 'question';
  if (tool === 'request_human') return 'hand';
  if (tool === 'model_call') return 'brain';
  if (tool === APPROVAL_CARD) return 'shield';
  return 'bolt';
}

export function toolLabel(name) {
  if (Object.hasOwn(CODE_TOOLS, str(name))) return CODE_TOOLS[name][1];
  const mcp = mcpTool(name);
  // The server reads like the other tool names; the tool keeps the spelling its server gave it.
  if (mcp) return `MCP ${mcp.server.replace(/_/g, ' ').toUpperCase()} · ${mcp.tool}`;
  if (isGpuTool(name)) return gpuToolLabel(name).toUpperCase();
  if (str(name).split('@')[0] === REQUEST_TOOL) return 'REQUEST WITH A SECRET';
  return str(name).replace(/_/g, ' ').toUpperCase() || 'TOOL';
}

/** One-line, human-readable summary of a call's arguments. lengths: of those that a clean-up has shortened. */
export function toolSummary(name, args, lengths = null) {
  const a = args && typeof args === 'object' ? args : {};
  let text;
  switch (name) {
    case 'shell_exec':
    case 'shell_background':
    case 'desktop_launch':
      text = str(a.command);
      break;
    case 'shell_job':
      text = `${str(a.action || 'read')} ${str(a.job_id)}`;
      break;
    case 'file_read':
    case 'file_write':
    case 'file_edit':
    case 'file_list':
    case 'image_view':
      text = str(a.path || '~');
      break;
    case REQUEST_TOOL:
      text = `${str(a.method || 'GET')} ${str(a.url)} · ${str(a.resource)} (${str(a.auth && a.auth.variable)})`;
      break;
    case 'browser_navigate':
      text = str(a.url);
      break;
    case 'browser_click':
      text = `element [${str(a.ref)}]`;
      break;
    case 'browser_type':
      text = `[${str(a.ref)}] “${str(a.text)}”${a.submit ? ' ⏎' : ''}`;
      break;
    case 'browser_press':
      text = str(a.key);
      break;
    case 'browser_scroll':
      text = `${str(a.direction || 'down')}${a.amount != null ? ` ${a.amount}` : ''}`;
      break;
    case 'browser_tabs':
      text = [a.action || 'list', a.index != null ? `#${a.index}` : '', str(a.url)].filter(Boolean).join(' ');
      break;
    case 'browser_eval':
      text = str(a.js);
      break;
    case 'browser_wait':
      text = a.text ? `for “${str(a.text)}”` : `${str(a.seconds ?? '')} s`;
      break;
    case 'desktop_click':
      text = `${a.double ? 'double ' : ''}${str(a.button || 'left')} @ ${str(a.x)}, ${str(a.y)}`;
      break;
    case 'desktop_type':
      text = `“${str(a.text)}”`;
      break;
    case 'desktop_key':
      text = str(a.keys);
      break;
    case 'desktop_windows':
      text = [a.action || 'list', str(a.id)].filter(Boolean).join(' ');
      break;
    case 'brain_read':
      text = str(a.name);
      break;
    case 'brain_search':
      text = str(a.query);
      break;
    case 'memory_write':
      text = `${str(a.mode || 'append')} · ${lengths?.content ?? str(a.content).length} chars`;
      break;
    case 'ask_user':
      text = str(a.question);
      break;
    case 'request_human':
      text = str(a.reason);
      break;
    case APPROVAL_CARD:
      text = `${str(a.action)}${a.destination ? ` → ${str(a.destination)}` : ''}`;
      break;
    case 'team_send':
    case 'team_task':
      text = `${name === 'team_task' ? 'Task' : kindLabel(a.kind)} to ${str(a.to)}: ${str(a.subject)}`;
      break;
    case 'team_reply':
      text = `to ${str(a.message_id)}: ${str(a.outcome)}${a.text ? `, ${str(a.text)}` : ''}`;
      break;
    case 'team_inbox':
      text = a.message_id != null ? `message ${str(a.message_id)}${a.part != null ? `, part ${str(a.part)}` : ''}` : 'new messages';
      break;
    case 'team_tasks':
      text = a.message_id != null ? `task ${str(a.message_id)}` : 'tasks it has sent';
      break;
    case 'team_cancel':
      text = `task ${str(a.message_id)}`;
      break;
    case 'team_escalate':
      text = str(a.subject);
      break;
    case 'team_directory':
      text = 'whom it can write to';
      break;
    case 'code_run_command':
      text = str(a.command);
      break;
    case 'code_read_file':
    case 'code_list_files':
    case 'code_edit_file':
    case 'code_write_file':
      text = str(a.path || 'the project folder');
      break;
    case 'code_find_files':
    case 'code_search':
      text = [str(a.pattern), a.path ? `in ${str(a.path)}` : '', a.include ? `(${str(a.include)})` : ''].filter(Boolean).join(' ');
      break;
    case 'code_explore':
    case 'code_todo':
      text = str(a.task);
      break;
    case 'code_model_call':
      text = str(a.model);
      break;
    default: {
      // Unknown tools and every MCP tool: the arguments as key=value.
      const keys = Object.keys(a);
      text = keys.length ? keys.map((k) => `${k}=${a[k] !== null && typeof a[k] === 'object' ? JSON.stringify(a[k]) : a[k]}`).join(' ') : '';
    }
  }
  return truncate(text.replace(/\s+/g, ' ').trim(), 160);
}

/** What the picture a tool call returned is: a screenshot, or (image_view) an image file. */
export const toolImageNoun = (name) => (name === 'image_view' ? 'Image' : 'Screenshot');

export function prettyArgs(args) {
  try {
    return JSON.stringify(args ?? {}, null, 2);
  } catch {
    return String(args);
  }
}

const TOOL_STATUS = {
  awaiting_approval: 'NEEDS APPROVAL',
  running: 'RUNNING',
  ok: 'DONE',
  error: 'FAILED',
  denied: 'DENIED',
  cancelled: 'CANCELLED',
};

export const toolStatusLabel = (status) => TOOL_STATUS[status] || str(status).toUpperCase();
