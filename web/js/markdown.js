// Small, safe markdown renderer (SPEC §5): headings, lists, code, inline code, links,
// bold/italic/strike, block quotes, tables. Input is untrusted (LLM output, web content).
//
// Two stages so the parser is DOM-free and testable:
//   parseMarkdown(text) → plain-object tree
//   renderMarkdown(text) → DocumentFragment built with createElement/text nodes only.
// No HTML is ever parsed: raw tags in the input come out as literal text.

const MAX_INLINE = 20000; // beyond this a paragraph is emitted as plain text (regex cost bound)
const MAX_DEPTH = 8;

const FENCE_RE = /^ {0,3}(`{3,}|~{3,})\s*([^\s`]*)[^`]*$/;
const HEADING_RE = /^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$/;
const HR_RE = /^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$/;
const QUOTE_RE = /^ {0,3}>[ ]?(.*)$/;
const LIST_RE = /^([ \t]*)([-*+]|\d{1,9}[.)])[ \t]+(.*)$/;
const TABLE_SEP_RE = /^ {0,3}\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$/;
const TASK_RE = /^\[([ xX])\][ \t]+(.*)$/;

const indentOf = (line) => {
  let n = 0;
  for (const ch of line) {
    if (ch === ' ') n += 1;
    else if (ch === '\t') n += 4;
    else break;
  }
  return n;
};

const isBlank = (line) => line.trim() === '';

function isBlockStart(line, next) {
  return FENCE_RE.test(line) || HEADING_RE.test(line) || HR_RE.test(line) || QUOTE_RE.test(line)
    || LIST_RE.test(line) || (line.includes('|') && next !== undefined && TABLE_SEP_RE.test(next));
}

/** Only http(s) and mailto links become anchors; anything else stays text. */
export function safeUrl(url) {
  const trimmed = String(url || '').trim();
  if (/^(https?:\/\/|mailto:)/i.test(trimmed) && !/[\u0000- "<>`]/.test(trimmed)) return trimmed;
  return null;
}

// --- inline -------------------------------------------------------------------------------

const INLINE_RE = new RegExp([
  '(\\\\[\\\\`*_{}\\[\\]()#+\\-.!|~<>])', // 1 escape
  '(`+)([\\s\\S]*?[^`])\\2(?!`)', // 2,3 code span
  '!?\\[((?:[^\\[\\]\\\\]|\\\\.)*)\\]\\(\\s*([^\\s()]*(?:\\([^\\s()]*\\)[^\\s()]*)*)(?:\\s+"[^"]*")?\\s*\\)', // 4,5 link
  '(\\*\\*|__)(?=\\S)([\\s\\S]*?\\S)\\6', // 6,7 strong
  '(~~)(?=\\S)([\\s\\S]*?\\S)~~', // 8,9 strike
  '(\\*|_)(?=\\S)([\\s\\S]*?\\S)\\10', // 10,11 em
  '<((?:https?:\\/\\/|mailto:)[^\\s<>]+)>', // 12 autolink
  '(https?:\\/\\/[^\\s<>]+)', // 13 bare url
  '(\\n)', // 14 line break
].join('|'), 'g');

const WORD_RE = /[A-Za-z0-9]/;

function pushText(out, text) {
  if (!text) return;
  if (typeof out[out.length - 1] === 'string') out[out.length - 1] += text;
  else out.push(text);
}

function unescapeMd(text) {
  return text.replace(/\\([\\`*_{}[\]()#+\-.!|~<>])/g, '$1');
}

export function parseInline(text, depth = 0) {
  const out = [];
  if (!text) return out;
  if (text.length > MAX_INLINE || depth > MAX_DEPTH) {
    out.push(text);
    return out;
  }
  const re = new RegExp(INLINE_RE.source, 'g');
  let pos = 0;
  let m;
  while ((m = re.exec(text)) !== null) {
    const start = m.index;
    // Underscore emphasis must not fire inside words (snake_case_names).
    const delim = m[6] || m[10];
    if (delim && delim[0] === '_') {
      const before = start > 0 ? text[start - 1] : '';
      const after = text[start + m[0].length] || '';
      if (WORD_RE.test(before) || WORD_RE.test(after)) {
        pushText(out, text.slice(pos, start + delim.length));
        pos = start + delim.length;
        re.lastIndex = pos;
        continue;
      }
    }
    pushText(out, text.slice(pos, start));
    pos = start + m[0].length;

    if (m[1]) {
      pushText(out, m[1][1]);
    } else if (m[2]) {
      let code = m[3];
      if (code.length > 2 && code.startsWith(' ') && code.endsWith(' ')) code = code.slice(1, -1);
      out.push({ t: 'code', text: code });
    } else if (m[4] !== undefined && m[0].endsWith(')') && (m[0][0] === '[' || m[0][0] === '!')) {
      const href = safeUrl(m[5]);
      const label = m[4] || m[5];
      if (href) out.push({ t: 'a', href, c: parseInline(unescapeMd(label), depth + 1).map(stripLinks) });
      else pushText(out, m[0]);
    } else if (m[6]) {
      out.push({ t: 'strong', c: parseInline(m[7], depth + 1) });
    } else if (m[8]) {
      out.push({ t: 'del', c: parseInline(m[9], depth + 1) });
    } else if (m[10]) {
      out.push({ t: 'em', c: parseInline(m[11], depth + 1) });
    } else if (m[12]) {
      const href = safeUrl(m[12]);
      if (href) out.push({ t: 'a', href, c: [m[12]] });
      else pushText(out, m[0]);
    } else if (m[13]) {
      let url = m[13];
      // Trailing punctuation belongs to the sentence, not the URL.
      let tail = '';
      for (;;) {
        const last = url[url.length - 1];
        if (/[.,;:!?'"*_~]/.test(last) || (last === ')' && !url.includes('(')) || last === ']') {
          tail = last + tail;
          url = url.slice(0, -1);
        } else {
          break;
        }
      }
      const href = safeUrl(url);
      if (href) out.push({ t: 'a', href, c: [url] });
      else pushText(out, url);
      // Re-scan the trimmed tail so closing emphasis markers still work.
      pos -= tail.length;
      re.lastIndex = pos;
    } else if (m[14]) {
      out.push({ t: 'br' });
    }
  }
  pushText(out, text.slice(pos));
  return out;
}

// Anchors cannot nest: flatten a link found inside link text to its children.
function stripLinks(node) {
  if (typeof node === 'string') return node;
  if (node.t === 'a') return { t: 'span', c: node.c.map(stripLinks) };
  if (node.c) return { ...node, c: node.c.map(stripLinks) };
  return node;
}

// --- blocks -------------------------------------------------------------------------------

function splitRow(line) {
  let text = line.trim();
  if (text.startsWith('|')) text = text.slice(1);
  if (text.endsWith('|') && !text.endsWith('\\|')) text = text.slice(0, -1);
  const cells = [];
  let cell = '';
  let inCode = false;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (ch === '\\' && text[i + 1] === '|') {
      cell += '|';
      i += 1;
    } else if (ch === '`') {
      inCode = !inCode;
      cell += ch;
    } else if (ch === '|' && !inCode) {
      cells.push(cell.trim());
      cell = '';
    } else {
      cell += ch;
    }
  }
  cells.push(cell.trim());
  return cells;
}

function parseList(lines, start, depth) {
  const first = LIST_RE.exec(lines[start]);
  const base = indentOf(first[1]);
  const ordered = /\d/.test(first[2]);
  const list = { t: 'list', ordered, start: ordered ? parseInt(first[2], 10) : 1, items: [] };
  let i = start;
  while (i < lines.length) {
    const m = LIST_RE.exec(lines[i]);
    if (!m) break;
    const ind = indentOf(m[1]);
    if (ind < base || ind > base + 1) break;
    if (/\d/.test(m[2]) !== ordered) break;
    const contentIndent = ind + m[2].length + 1;
    const body = [m[3]];
    i += 1;
    while (i < lines.length) {
      const line = lines[i];
      if (isBlank(line)) {
        // A blank line stays inside the item only when what follows is indented under it.
        let j = i + 1;
        while (j < lines.length && isBlank(lines[j])) j += 1;
        if (j < lines.length && indentOf(lines[j]) >= Math.min(contentIndent, base + 2)) {
          body.push('');
          i += 1;
          continue;
        }
        break;
      }
      const lm = LIST_RE.exec(line);
      const lind = indentOf(line);
      if (lm && lind <= base + 1) break;
      if (!lm && lind <= base && isBlockStart(line, lines[i + 1])) break;
      // Strip up to the item's content indent so nested blocks parse at column 0.
      let cut = 0;
      let width = 0;
      while (cut < line.length && width < contentIndent && (line[cut] === ' ' || line[cut] === '\t')) {
        width += line[cut] === '\t' ? 4 : 1;
        cut += 1;
      }
      body.push(line.slice(cut));
      i += 1;
    }
    let task = null;
    const tm = TASK_RE.exec(body[0]);
    if (tm) {
      task = tm[1] !== ' ';
      body[0] = tm[2];
    }
    list.items.push({ task, c: parseBlocks(body, depth + 1) });
    // Blank lines between sibling items (a "loose" list) do not end the list.
    let j = i;
    while (j < lines.length && isBlank(lines[j])) j += 1;
    if (j > i && j < lines.length) {
      const nm = LIST_RE.exec(lines[j]);
      if (nm && indentOf(nm[1]) >= base && indentOf(nm[1]) <= base + 1 && /\d/.test(nm[2]) === ordered) i = j;
    }
  }
  return [list, i];
}

function parseBlocks(lines, depth) {
  const blocks = [];
  if (depth > MAX_DEPTH) {
    const text = lines.join('\n').trim();
    if (text) blocks.push({ t: 'p', c: [text] });
    return blocks;
  }
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (isBlank(line)) {
      i += 1;
      continue;
    }

    const fence = FENCE_RE.exec(line);
    if (fence) {
      const marker = fence[1];
      const closeRe = new RegExp(`^ {0,3}${marker[0]}{${marker.length},}[ \\t]*$`);
      const code = [];
      i += 1;
      // An unterminated fence (still streaming) runs to the end of the text.
      while (i < lines.length && !closeRe.test(lines[i])) {
        code.push(lines[i]);
        i += 1;
      }
      i += 1;
      blocks.push({ t: 'code', lang: fence[2] || '', text: code.join('\n') });
      continue;
    }

    const heading = HEADING_RE.exec(line);
    if (heading) {
      blocks.push({ t: 'h', level: heading[1].length, c: parseInline(heading[2]) });
      i += 1;
      continue;
    }

    if (HR_RE.test(line)) {
      blocks.push({ t: 'hr' });
      i += 1;
      continue;
    }

    if (QUOTE_RE.test(line)) {
      const inner = [];
      while (i < lines.length && !isBlank(lines[i])) {
        const q = QUOTE_RE.exec(lines[i]);
        if (q) inner.push(q[1]);
        else if (isBlockStart(lines[i], lines[i + 1])) break;
        else inner.push(lines[i]); // lazy continuation
        i += 1;
      }
      blocks.push({ t: 'quote', c: parseBlocks(inner, depth + 1) });
      continue;
    }

    if (line.includes('|') && i + 1 < lines.length && TABLE_SEP_RE.test(lines[i + 1]) && lines[i + 1].includes('-')) {
      const head = splitRow(line);
      const seps = splitRow(lines[i + 1]);
      if (seps.length === head.length) {
        const align = seps.map((s) => {
          const left = s.startsWith(':');
          const right = s.endsWith(':');
          if (left && right) return 'center';
          if (right) return 'right';
          return left ? 'left' : '';
        });
        const rows = [];
        i += 2;
        while (i < lines.length && !isBlank(lines[i]) && lines[i].includes('|')) {
          const cells = splitRow(lines[i]).slice(0, head.length);
          while (cells.length < head.length) cells.push('');
          rows.push(cells.map((c) => parseInline(c)));
          i += 1;
        }
        blocks.push({ t: 'table', align, head: head.map((c) => parseInline(c)), rows });
        continue;
      }
    }

    if (LIST_RE.test(line)) {
      const [list, next] = parseList(lines, i, depth);
      blocks.push(list);
      i = next;
      continue;
    }

    const para = [line.trim()];
    i += 1;
    while (i < lines.length && !isBlank(lines[i]) && !isBlockStart(lines[i], lines[i + 1])) {
      para.push(lines[i].trim());
      i += 1;
    }
    blocks.push({ t: 'p', c: parseInline(para.join('\n')) });
  }
  return blocks;
}

export function parseMarkdown(text) {
  const source = String(text ?? '').replace(/\r\n?/g, '\n');
  return parseBlocks(source.split('\n'), 0);
}

// --- DOM ----------------------------------------------------------------------------------

function inlineToDom(parent, nodes) {
  for (const node of nodes) {
    if (typeof node === 'string') {
      parent.append(document.createTextNode(node));
    } else if (node.t === 'br') {
      parent.append(document.createElement('br'));
    } else if (node.t === 'code') {
      const code = document.createElement('code');
      code.textContent = node.text;
      parent.append(code);
    } else if (node.t === 'a') {
      const a = document.createElement('a');
      a.href = node.href;
      a.target = '_blank';
      a.rel = 'noopener noreferrer';
      inlineToDom(a, node.c);
      parent.append(a);
    } else {
      const tag = { strong: 'strong', em: 'em', del: 'del', span: 'span' }[node.t] || 'span';
      const el = document.createElement(tag);
      inlineToDom(el, node.c || []);
      parent.append(el);
    }
  }
}

function blocksToDom(parent, blocks, tight = false) {
  for (const block of blocks) {
    switch (block.t) {
      case 'p': {
        if (tight) {
          inlineToDom(parent, block.c);
        } else {
          const p = document.createElement('p');
          inlineToDom(p, block.c);
          parent.append(p);
        }
        break;
      }
      case 'h': {
        const el = document.createElement(`h${Math.min(6, Math.max(1, block.level))}`);
        inlineToDom(el, block.c);
        parent.append(el);
        break;
      }
      case 'code': {
        const pre = document.createElement('pre');
        const code = document.createElement('code');
        code.textContent = block.text;
        if (block.lang) pre.dataset.lang = block.lang.slice(0, 24);
        pre.append(code);
        parent.append(pre);
        break;
      }
      case 'hr':
        parent.append(document.createElement('hr'));
        break;
      case 'quote': {
        const quote = document.createElement('blockquote');
        blocksToDom(quote, block.c);
        parent.append(quote);
        break;
      }
      case 'list': {
        const list = document.createElement(block.ordered ? 'ol' : 'ul');
        if (block.ordered && block.start !== 1 && Number.isFinite(block.start)) list.start = block.start;
        for (const item of block.items) {
          const li = document.createElement('li');
          if (item.task !== null) {
            li.className = 'task';
            const box = document.createElement('input');
            box.type = 'checkbox';
            box.checked = item.task;
            box.disabled = true;
            li.append(box);
          }
          // Tight item: a single paragraph (optionally followed by nested lists) is not wrapped.
          const isTight = item.c.length > 0 && item.c[0].t === 'p' && item.c.slice(1).every((b) => b.t === 'list');
          if (isTight) {
            inlineToDom(li, item.c[0].c);
            blocksToDom(li, item.c.slice(1));
          } else {
            blocksToDom(li, item.c);
          }
          list.append(li);
        }
        parent.append(list);
        break;
      }
      case 'table': {
        const wrap = document.createElement('div');
        wrap.className = 'md-table';
        const table = document.createElement('table');
        const thead = document.createElement('thead');
        const headRow = document.createElement('tr');
        block.head.forEach((cell, col) => {
          const th = document.createElement('th');
          if (block.align[col]) th.classList.add(`al-${block.align[col]}`);
          inlineToDom(th, cell);
          headRow.append(th);
        });
        thead.append(headRow);
        const tbody = document.createElement('tbody');
        for (const row of block.rows) {
          const tr = document.createElement('tr');
          row.forEach((cell, col) => {
            const td = document.createElement('td');
            if (block.align[col]) td.classList.add(`al-${block.align[col]}`);
            inlineToDom(td, cell);
            tr.append(td);
          });
          tbody.append(tr);
        }
        table.append(thead, tbody);
        wrap.append(table);
        parent.append(wrap);
        break;
      }
      default:
        break;
    }
  }
}

/** Render markdown into a DocumentFragment. */
export function renderMarkdown(text) {
  const fragment = document.createDocumentFragment();
  blocksToDom(fragment, parseMarkdown(text));
  return fragment;
}

/** Replace the contents of node with rendered markdown. */
export function setMarkdown(node, text) {
  const fragment = renderMarkdown(text);
  while (node.firstChild) node.removeChild(node.firstChild);
  node.append(fragment);
  return node;
}
