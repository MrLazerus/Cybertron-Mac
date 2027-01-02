// The Code tab's editor: a textarea, so that undo, touch keyboards, input methods and screen readers work as everywhere,
// with line numbers, colours and the finds drawn behind it for the lines that can be seen.

import { add, button, h, replace } from './dom.js';
import { colourLine, languageOf } from './code-syntax.js';

const LINE = 19; // px, as in code.css: every line has the same height
const PAD = 8; // px, above the first line
const SPARE = 12; // lines drawn above and below what can be seen
const LONG_LINE = 4000; // with longer lines there are no colours
const MAX_FINDS = 5000;

/**
 * Line ends: a textarea turns every kind into \n. Files that use only one kind get it back when they are saved.
 * Returns {text, crlf} or null for a mix, which could not be saved as it was.
 */
export function splitEnds(text) {
  const plain = text.replace(/\r\n/g, '\n');
  if (plain.includes('\r')) return null;
  const crlf = plain.length !== text.length;
  return crlf && plain.replace(/\n/g, '\r\n') !== text ? null : { text: plain, crlf };
}

/** What Tab puts in: as the file does it, else four spaces. */
export function indentOf(text) {
  const begins = Array.from(text.slice(0, 100000).matchAll(/^(\t|(?: {2})+(?! ))/gm), (m) => m[1]); // an odd number is a comment or a layout
  const tabs = begins.filter((b) => b === '\t').length;
  if (tabs * 2 > begins.length) return '\t';
  const small = begins.filter((b) => b !== '\t' && b.length % 4).length;
  return small * 5 > begins.length ? '  ' : '    ';
}

/** Where a text is found, as places in it; capital letters do not count. */
export function findAll(text, wanted) {
  const places = [];
  if (!wanted) return places;
  const low = text.toLowerCase();
  const same = low.length === text.length; // else the places would be wrong: then capitals count
  const [where, what] = same ? [low, wanted.toLowerCase()] : [text, wanted];
  for (let at = where.indexOf(what); at !== -1 && places.length < MAX_FINDS; at = where.indexOf(what, at + what.length)) places.push(at);
  return places;
}

/** Which of the sorted places comes first at or after a position. */
function firstFrom(places, position) {
  let low = 0;
  let high = places.length;
  while (low < high) {
    const mid = (low + high) >> 1;
    if (places[mid] < position) low = mid + 1;
    else high = mid;
  }
  return low;
}

/**
 * {path, text, label, onChange(), onSave()}. Returns {root, text, dirty, setText(text), saved(text), find(), undo(), redo(), focus(), shown(), destroy()}.
 * text has \n as line end.
 */
export function createEditor({ path, text, label, onChange, onSave }) {
  const language = languageOf(path);
  let base = text; // what the file has
  let lines = [];
  let starts = []; // where each line begins
  let states = []; // of the scanner, in front of each line
  let coloured = Boolean(language);
  let indent = indentOf(text);
  let finds = [];
  let chosen = -1;
  let leaving = false; // Esc was pressed: the next Tab leaves the editor
  let frame = 0;

  const gutter = h('pre', { class: 'ce-gutter', 'aria-hidden': 'true' });
  const marks = h('pre', { class: 'ce-layer ce-marks', 'aria-hidden': 'true' });
  const colours = h('pre', { class: 'ce-layer', 'aria-hidden': 'true' });
  const tip = h('p', { class: 'sr-only', id: `ce-tip-${Math.random().toString(36).slice(2)}`, text: 'Tab indents. To leave the editor with the keyboard, press Escape and then Tab. Control or Command S saves, F finds.' });
  const area = h('textarea', { class: 'ce-area', wrap: 'off', spellcheck: false, autocomplete: 'off', autocapitalize: 'off', 'aria-label': label, 'aria-describedby': tip.id });
  const page = h('div', { class: 'ce-page' }, marks, colours, area);

  const findInput = h('input', { type: 'text', class: 'ce-find-input', placeholder: 'Find', 'aria-label': 'Find in this file', autocomplete: 'off', spellcheck: false });
  const findCount = h('span', { class: 'muted small ce-find-count', role: 'status' });
  const findBar = h('div', { class: 'ce-find', role: 'search', hidden: true }, findInput, findCount,
    button('Previous', { icon: 'chevron', iconOnly: true, cls: 'ghost small code-up', onClick: () => step(-1) }),
    button('Next', { icon: 'chevron', iconOnly: true, cls: 'ghost small code-down', onClick: () => step(1) }),
    button('Close find', { icon: 'close', iconOnly: true, cls: 'ghost small', onClick: () => closeFind() }));
  const root = h('div', { class: 'ce' }, findBar, h('div', { class: 'ce-body' }, gutter, page), tip);

  // --- drawing -------------------------------------------------------------------------------
  function take(value) {
    const next = value.split('\n');
    let same = 0; // the lines before the change keep their state
    while (same < next.length && same < lines.length && next[same] === lines[same]) same += 1;
    lines = next;
    states.length = Math.min(states.length, same + 1);
    starts = new Array(lines.length);
    let at = 0;
    let longest = 0;
    for (let i = 0; i < lines.length; i += 1) {
      starts[i] = at;
      at += lines[i].length + 1;
      if (lines[i].length > longest) longest = lines[i].length;
    }
    coloured = Boolean(language) && longest <= LONG_LINE;
    page.classList.toggle('is-plain', !coloured);
    gutter.style.width = `${String(lines.length).length + 3}ch`;
  }

  /** What is drawn behind a line: the text again, with a mark at each find. */
  function markedLine(i, out) {
    const from = starts[i];
    let done = 0;
    for (let n = firstFrom(finds, from); n < finds.length && finds[n] < from + lines[i].length; n += 1) {
      const at = finds[n] - from;
      out.push(lines[i].slice(done, at), h('mark', { class: n === chosen ? 'is-chosen' : '', text: lines[i].slice(at, at + findInput.value.length) }));
      done = at + findInput.value.length;
    }
    out.push(lines[i].slice(done), '\n');
  }

  function draw() {
    frame = 0;
    const top = area.scrollTop;
    const first = Math.max(0, Math.floor((top - PAD) / LINE) - SPARE);
    const last = Math.min(lines.length, Math.ceil((top + area.clientHeight) / LINE) + SPARE);
    const numbers = [];
    for (let i = first; i < last; i += 1) numbers.push(i + 1);
    gutter.textContent = numbers.join('\n');
    const offset = PAD + first * LINE - top;
    gutter.style.transform = `translateY(${offset}px)`;
    colours.style.transform = marks.style.transform = `translate(${-area.scrollLeft}px, ${offset}px)`;
    if (coloured) {
      if (!states.length) states = [''];
      while (states.length <= first) states.push(colourLine(language, lines[states.length - 1], states[states.length - 1]).state);
      const out = [];
      for (let i = first; i < last; i += 1) {
        const line = colourLine(language, lines[i], states[i]);
        states[i + 1] = line.state;
        for (const [kind, part] of line.parts) out.push(kind ? h('span', { class: `cs-${kind}`, text: part }) : part);
        out.push('\n');
      }
      replace(colours, out);
    } else {
      replace(colours);
    }
    const marked = [];
    if (finds.length) for (let i = first; i < last; i += 1) markedLine(i, marked);
    replace(marks, marked);
  }
  const drawSoon = () => {
    if (!frame) frame = requestAnimationFrame(draw);
  };
  const watcher = new ResizeObserver(drawSoon);
  watcher.observe(area);

  function changed() {
    take(area.value);
    if (!findBar.hidden) search();
    drawSoon();
    onChange?.();
  }

  // --- typing ------------------------------------------------------------------------------------
  /** Put text in place of the selection, so that undo knows about it. */
  function insert(value) {
    area.focus();
    if (document.execCommand?.(value ? 'insertText' : 'delete', false, value)) return;
    area.setRangeText(value, area.selectionStart, area.selectionEnd, 'end');
    changed();
  }

  function indentLines(back) {
    const { selectionStart: from, selectionEnd: to } = area;
    const value = area.value;
    const start = from ? value.lastIndexOf('\n', from - 1) + 1 : 0;
    const inside = to > from && value[to - 1] === '\n' ? to - 1 : to; // a line that is only touched at its beginning is not meant
    const stop = value.indexOf('\n', inside) === -1 ? value.length : value.indexOf('\n', inside);
    const before = value.slice(start, stop).split('\n');
    const after = before.map((line) => (!back ? (line ? indent + line : line) : line.startsWith('\t') ? line.slice(1) : line.replace(new RegExp(`^ {1,${indent === '\t' ? 4 : indent.length}}`), '')));
    if (after.join('\n') === before.join('\n')) return;
    area.setSelectionRange(start, stop);
    insert(after.join('\n'));
    const first = after[0].length - before[0].length;
    const all = after.join('\n').length - before.join('\n').length;
    area.setSelectionRange(Math.max(start, from + first), Math.max(start, to + all));
  }

  area.addEventListener('keydown', (e) => {
    if (e.isComposing || e.keyCode === 229) return;
    if (e.key === 'Tab' && !e.ctrlKey && !e.metaKey && !e.altKey) {
      if (leaving) return;
      e.preventDefault();
      if (e.shiftKey || area.value.slice(area.selectionStart, area.selectionEnd).includes('\n')) indentLines(e.shiftKey);
      else insert(indent);
    } else if (e.key === 'Enter' && !e.shiftKey && !e.ctrlKey && !e.metaKey && !e.altKey) {
      const from = area.value.lastIndexOf('\n', area.selectionStart - 1) + 1;
      const [space] = /^[ \t]*/.exec(area.value.slice(from, area.selectionStart));
      if (space) {
        e.preventDefault();
        insert(`\n${space}`);
      }
    }
    if (!['Shift', 'Control', 'Alt', 'Meta'].includes(e.key)) leaving = e.key === 'Escape';
  });
  area.addEventListener('blur', () => {
    leaving = false;
  });
  area.addEventListener('input', changed);
  area.addEventListener('scroll', drawSoon, { passive: true });
  root.addEventListener('keydown', (e) => {
    if (!(e.ctrlKey || e.metaKey) || e.altKey || e.shiftKey) return;
    if (e.key.toLowerCase() === 's') {
      e.preventDefault();
      onSave?.();
    } else if (e.key.toLowerCase() === 'f') {
      e.preventDefault();
      openFind();
    }
  });

  // --- find -----------------------------------------------------------------------------------------
  function search() {
    finds = findAll(area.value, findInput.value);
    chosen = finds.length ? Math.min(Math.max(chosen, 0), finds.length - 1) : -1;
    tell();
  }
  function tell() {
    findCount.textContent = !findInput.value ? '' : !finds.length ? 'Not found' : `${chosen + 1} of ${finds.length}${finds.length === MAX_FINDS ? ' or more' : ''}`;
  }
  /** Bring the chosen find into view, and select it. */
  function reveal() {
    if (chosen === -1) return;
    const place = finds[chosen];
    area.setSelectionRange(place, place + findInput.value.length);
    let line = firstFrom(starts, place + 1) - 1;
    const y = line * LINE;
    if (y < area.scrollTop + LINE || y > area.scrollTop + area.clientHeight - 3 * LINE) area.scrollTop = Math.max(0, y - area.clientHeight / 2);
    const probe = h('span', { text: lines[line].slice(0, place - starts[line]) });
    add(marks, probe); // measured, and gone with the next drawing
    const x = probe.offsetWidth;
    if (x < area.scrollLeft || x > area.scrollLeft + area.clientWidth - 80) area.scrollLeft = Math.max(0, x - area.clientWidth / 2);
    drawSoon();
  }
  function step(by) {
    if (!finds.length) return;
    chosen = (chosen + by + finds.length) % finds.length;
    tell();
    reveal();
  }
  function openFind() {
    const picked = area.value.slice(area.selectionStart, area.selectionEnd);
    if (findBar.hidden && picked && picked.length < 200 && !picked.includes('\n')) findInput.value = picked;
    findBar.hidden = false;
    findInput.focus();
    findInput.select();
    from();
  }
  /** Search again, from where the cursor is. */
  function from() {
    finds = findAll(area.value, findInput.value);
    const next = firstFrom(finds, area.selectionStart);
    chosen = finds.length ? (next === finds.length ? 0 : next) : -1;
    tell();
    reveal();
    drawSoon();
  }
  function closeFind() {
    findBar.hidden = true;
    finds = [];
    chosen = -1;
    drawSoon();
    area.focus();
  }
  findInput.addEventListener('input', from);
  findBar.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      e.preventDefault();
      closeFind();
    } else if (e.key === 'Enter' && e.target === findInput) {
      e.preventDefault();
      step(e.shiftKey ? -1 : 1);
    }
  });

  function history(command) {
    area.focus();
    document.execCommand?.(command);
  }

  area.value = text;
  area.setSelectionRange?.(0, 0);
  take(text);
  drawSoon();

  return {
    root,
    get text() {
      return area.value;
    },
    get dirty() {
      return area.value !== base;
    },
    /** The file has another text now: show it, at the same place. */
    setText(value) {
      const at = [area.scrollTop, area.scrollLeft, area.selectionStart];
      base = value;
      indent = indentOf(value);
      area.value = value;
      area.setSelectionRange(Math.min(at[2], value.length), Math.min(at[2], value.length));
      [area.scrollTop, area.scrollLeft] = at;
      changed();
    },
    /** This text is in the file now; meanwhile more may have been typed. */
    saved(value) {
      base = value;
      onChange?.();
    },
    find: openFind,
    undo: () => history('undo'),
    redo: () => history('redo'),
    focus: () => area.focus(),
    /** It is on the page again: what the browser forgot about it is set again. */
    shown: drawSoon,
    get place() {
      return [area.scrollTop, area.scrollLeft];
    },
    set place([top, left]) {
      area.scrollTop = top;
      area.scrollLeft = left;
      drawSoon();
    },
    destroy() {
      watcher.disconnect();
      if (frame) cancelAnimationFrame(frame);
    },
  };
}
