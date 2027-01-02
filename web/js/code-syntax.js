// Colours for the Code tab's editor: a small scanner for comments, texts, numbers and key words, one line at a time.
// It does not understand a language, and a wrong colour does no harm. Nothing here touches the document.

const words = (text) => new Set(text.split(' '));

const C_LIKE = { line: '//', block: [['/*', '*/']], quotes: '"\'' };
const SCRIPT = words('as async await break case catch class const continue debugger default delete do else enum export extends false from finally for '
  + 'function get if implements import in instanceof interface let new null of private public readonly return set static super switch this throw true '
  + 'try type typeof undefined var void while with yield');
const C_WORDS = words('abstract auto bool boolean break byte case catch char class const continue default defer do double else enum extends extern '
  + 'false final finally float fn for func go goto if impl implements import in int interface let long loop map match mod move mut namespace new nil '
  + 'null nullptr package private protected pub public range return self short signed sizeof static string struct super switch template this throw '
  + 'throws trait true try type typedef union unsafe unsigned use using var virtual void volatile where while');

const LANGUAGES = {
  script: { ...C_LIKE, long: ['`'], words: SCRIPT },
  c: { ...C_LIKE, words: C_WORDS },
  go: { ...C_LIKE, long: ['`'], words: C_WORDS },
  rust: { ...C_LIKE, quotes: '"', words: C_WORDS }, // 'a is a lifetime
  css: { block: [['/*', '*/']], quotes: '"\'', words: words('important media supports keyframes import container') },
  json: { quotes: '"', words: words('true false null') },
  python: { line: '#', long: ['"""', "'''"], quotes: '"\'', words: words('and as assert async await break case class continue def del elif else except '
    + 'False finally for from global if import in is lambda match None nonlocal not or pass raise return self True try while with yield') },
  ruby: { line: '#', quotes: '"\'', words: words('alias and begin break case class def do else elsif end ensure false for if in module next nil not or '
    + 'redo rescue retry return self super then true undef unless until when while yield require') },
  shell: { line: '#', spaced: true, quotes: '"\'', words: words('case do done elif else esac export fi for function if in local return select set shift '
    + 'then until while exit source') },
  config: { line: '#', spaced: true, quotes: '"\'', words: words('true false null yes no on off') },
  sql: { line: '--', block: [['/*', '*/']], quotes: '"\'', words: words('add all alter and as asc begin by case check column commit constraint create '
    + 'default delete desc distinct drop else end exists foreign from group having if in index inner insert integer into is join key left like limit not '
    + 'null on or order outer primary references rollback select set table text then transaction union unique update values view when where with'), anyCase: true },
  markup: { block: [['<!--', '-->']], quotes: '"', tags: true, words: words('') },
};

const BY_END = {
  js: 'script', mjs: 'script', cjs: 'script', jsx: 'script', ts: 'script', tsx: 'script', c: 'c', h: 'c', cc: 'c', cpp: 'c', hpp: 'c', cs: 'c', java: 'c',
  kt: 'c', swift: 'c', php: 'c', scala: 'c', dart: 'c', go: 'go', rs: 'rust', css: 'css', scss: 'css', less: 'css', json: 'json', py: 'python', pyi: 'python',
  rb: 'ruby', sh: 'shell', bash: 'shell', zsh: 'shell', mk: 'shell', yml: 'config', yaml: 'config', toml: 'config', ini: 'config', conf: 'config', cfg: 'config',
  env: 'config', sql: 'sql', html: 'markup', htm: 'markup', xml: 'markup', svg: 'markup', vue: 'markup',
};
const BY_NAME = { makefile: 'shell', dockerfile: 'shell', '.bashrc': 'shell', '.profile': 'shell', '.gitignore': 'config', '.env': 'config' };

/** The language of a file by its name, or null: then it has no colours. */
export function languageOf(path) {
  const name = String(path).split('/').pop().toLowerCase();
  const end = name.includes('.') ? name.split('.').pop() : '';
  const found = Object.hasOwn(BY_NAME, name) ? BY_NAME[name] : Object.hasOwn(BY_END, end) ? BY_END[end] : null;
  return found ? LANGUAGES[found] : null;
}

/** Where a long text or comment ends, or -1. A backslash in front of the end of a text takes its meaning away. */
function endOf(line, from, close) {
  const comment = close === '*/' || close === '-->';
  for (let at = line.indexOf(close, from); at !== -1; at = line.indexOf(close, at + 1)) {
    let slashes = 0;
    while (!comment && line[at - 1 - slashes] === '\\' && at - 1 - slashes >= from) slashes += 1;
    if (slashes % 2 === 0) return at + close.length;
  }
  return -1;
}

const WORD = /[A-Za-z_$][\w$]*/y;
const NUMBER = /\d[\w.]*/y;
const TAG = /<\/?[A-Za-z][\w:-]*/y;
const at = (regex, line, from) => {
  regex.lastIndex = from;
  const match = regex.exec(line);
  return match ? match[0].length : 0;
};

/**
 * One line. state: '' or what closes the comment or text that an earlier line began.
 * Returns {parts: [[kind, text]], state}; kind: '' | 'comment' | 'text' | 'number' | 'word'. The parts add up to the line.
 */
export function colourLine(language, line, state = '') {
  const parts = [];
  const put = (kind, text) => {
    const last = parts[parts.length - 1];
    if (!text) return;
    if (last && last[0] === kind) last[1] += text;
    else parts.push([kind, text]);
  };
  const kindOf = (close) => (close === '*/' || close === '-->' ? 'comment' : 'text');
  let i = 0;
  const until = (close, from) => {
    const end = endOf(line, from, close);
    put(kindOf(close), line.slice(i, end === -1 ? undefined : end));
    i = end === -1 ? line.length : end;
    return end === -1 ? close : '';
  };
  let open = state ? until(state, 0) : '';
  while (!open && i < line.length) {
    const char = line[i];
    if (language.line && line.startsWith(language.line, i) && (!language.spaced || i === 0 || /\s/.test(line[i - 1]))) {
      put('comment', line.slice(i));
      break;
    }
    const block = language.block?.find(([start]) => line.startsWith(start, i));
    const long = language.long?.find((mark) => line.startsWith(mark, i));
    if (block) {
      open = until(block[1], i + block[0].length);
    } else if (long) {
      open = until(long, i + long.length);
    } else if (language.quotes.includes(char)) {
      const end = endOf(line, i + 1, char);
      put('text', line.slice(i, end === -1 ? undefined : end));
      i = end === -1 ? line.length : end;
    } else {
      const tag = language.tags ? at(TAG, line, i) : 0;
      const word = tag || at(WORD, line, i);
      const size = word || at(NUMBER, line, i) || 1;
      const text = line.slice(i, i + size);
      const known = tag || (word && language.words.has(language.anyCase ? text.toLowerCase() : text));
      put(known ? 'word' : !word && size && /\d/.test(char) ? 'number' : '', text);
      i += size;
    }
  }
  return { parts, state: open };
}
