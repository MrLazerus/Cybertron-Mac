// Per-program message timeline cache. Loads pages from /api/programs/{id}/messages and folds the
// message.* SSE events into them, then tells the chat view exactly what changed:
//   emit('timeline', {programId, type: 'reset'|'append'|'prepend'|'update'|'delta'|'remove'|'stale', ...})

import { api, withQuery } from './api.js';
import { emit, on } from './store.js';

const PAGE = 100;
const HEAL_FIRST_MS = 150; // first refetch after a gap in the delta stream
const HEAL_RETRY_MS = 2200; // later ones: the server persists streaming text about every 2 s
const HEAL_TRIES = 6;
const caches = new Map();

function blank() {
  return {
    list: [], byId: new Map(), hasMore: false, loaded: false, loading: null, loadingOlder: null, error: null,
    pending: [], // message.* events that arrived while a page was being fetched
    held: new Map(), // message id → deltas that could not be joined to the text we have
    dead: new Set(), // message ids whose gap could not be healed; they wait for message.updated
    healTimer: 0, healTries: 0,
    stale: false, // set by 'resync': local streaming text may have missed its ending
    again: false, // a reload was asked for while one was already in flight
  };
}

export function timeline(programId) {
  const key = Number(programId);
  if (!caches.has(key)) caches.set(key, blank());
  return caches.get(key);
}

function insertSorted(cache, message) {
  const list = cache.list;
  if (!list.length || list[list.length - 1].id < message.id) {
    list.push(message);
  } else {
    let i = list.length - 1;
    while (i >= 0 && list[i].id > message.id) i -= 1;
    list.splice(i + 1, 0, message);
  }
  cache.byId.set(message.id, message);
}

/** UTF-16 index of the code point at position `count` (so offsets may use either unit). */
function codePointIndex(text, count) {
  let index = 0;
  for (let n = 0; n < count; n += 1) {
    if (index >= text.length) return -1;
    index += text.codePointAt(index) > 0xffff ? 2 : 1;
  }
  return index;
}

/**
 * Join a streamed chunk to the text we hold. `offset` is the length of the field on the server
 * before this chunk (message.delta "offset"). Returns the new text, or null when the chunk
 * starts beyond what we have (a gap: something was missed) or does not line up with it.
 * A chunk we already have, wholly or in part, is not appended twice. The offset is accepted in
 * UTF-16 units or in code points; an overlap is only trusted when the characters agree.
 */
export function stitch(current, offset, chunk) {
  const have = current || '';
  const text = chunk || '';
  if (!Number.isInteger(offset) || offset < 0) return null;
  const starts = [offset];
  const alt = codePointIndex(have, offset);
  if (alt !== -1 && alt !== offset) starts.push(alt);
  for (const start of starts) {
    if (start > have.length) continue;
    const tail = have.slice(start);
    if (text.startsWith(tail)) return have + text.slice(tail.length);
    if (tail.startsWith(text)) return have;
  }
  return null;
}

function scheduleHeal(key, cache) {
  if (cache.healTimer || caches.get(key) !== cache) return;
  if (cache.healTries >= HEAL_TRIES) {
    // Give up on these messages: message.updated at the end of the stream carries the full
    // text. Appending further chunks would only leave a hole in the middle.
    for (const mid of cache.held.keys()) cache.dead.add(mid);
    cache.held.clear();
    cache.healTries = 0;
    return;
  }
  const delay = cache.healTries ? HEAL_RETRY_MS : HEAL_FIRST_MS;
  cache.healTries += 1;
  cache.healTimer = setTimeout(() => {
    cache.healTimer = 0;
    if (caches.get(key) !== cache || !cache.held.size) return;
    loadLatest(key, { force: true }).catch(() => {});
  }, delay);
}

/** After a fresh page: join the deltas that were waiting for the text before them. */
function drainHeld(key, cache) {
  for (const [mid, chunks] of Array.from(cache.held)) {
    const message = cache.byId.get(mid);
    if (!message) continue; // not in the page yet; the next heal or message.updated settles it
    let used = 0;
    const touched = new Set();
    for (const chunk of chunks) {
      const joined = stitch(message[chunk.field], chunk.offset, chunk.text);
      if (joined == null) break;
      if (joined !== (message[chunk.field] || '')) {
        message[chunk.field] = joined;
        touched.add(chunk.field);
      }
      used += 1;
    }
    if (used === chunks.length) cache.held.delete(mid);
    else chunks.splice(0, used);
    if (used) message.streaming = true;
    if (touched.size) emit('timeline', { programId: key, type: 'update', message });
  }
  if (cache.held.size) scheduleHeal(key, cache);
  else cache.healTries = 0;
}

/** Load (or reload) the newest page. Concurrent callers share one request. */
export function loadLatest(programId, { force = false } = {}) {
  const key = Number(programId);
  const cache = timeline(key);
  if (cache.loading) return cache.loading;
  if (cache.loaded && !force) return Promise.resolve(cache);
  cache.pending = [];
  cache.loading = (async () => {
    try {
      const res = await api.get(withQuery(`/api/programs/${key}/messages`, { limit: PAGE }));
      const messages = (Array.isArray(res?.messages) ? res.messages : []).slice().sort((a, b) => a.id - b.id);
      // Refreshing a timeline that already has history loaded (after a reconnect): keep the
      // older pages and replace everything from the fetched page onward, so a reader who
      // scrolled up does not lose their place. A gap between the two means too much was
      // missed; then the fetched page simply replaces the cache.
      const previous = cache.list;
      const before = cache.byId;
      const trustLocal = !cache.stale;
      const overlaps = previous.length > 0 && messages.length > 0
        && previous[previous.length - 1].id >= messages[0].id && previous[0].id < messages[0].id;
      const kept = overlaps ? previous.filter((m) => m.id < messages[0].id) : [];
      cache.list = [];
      cache.byId = new Map();
      for (const m of kept) insertSorted(cache, m);
      for (const m of messages) {
        // The page holds what was last written to the database, which for a message that is
        // still streaming can be up to ~2 s behind what the deltas already gave us. Text only
        // grows while it streams, so the longer of the two is the newer one.
        const local = trustLocal ? before.get(m.id) : null;
        if (local && local.streaming) {
          let ahead = false;
          for (const field of ['content', 'reasoning']) {
            const mine = local[field] || '';
            const theirs = m[field] || '';
            if (mine.length > theirs.length && mine.startsWith(theirs)) {
              m[field] = mine;
              ahead = true;
            }
          }
          if (ahead) m.streaming = true;
        }
        insertSorted(cache, m);
      }
      cache.hasMore = overlaps ? cache.hasMore : Boolean(res?.has_more);
      cache.loaded = true;
      cache.stale = false;
      cache.error = null;
      emit('timeline', { programId: key, type: 'reset' });
      // Events that arrived while the request was in flight are newer than the page (or
      // already part of it): replay them on top. Replay is idempotent, see replayPending.
      replayPending(cache);
      drainHeld(key, cache);
    } catch (err) {
      cache.pending = [];
      cache.error = err;
      emit('timeline', { programId: key, type: 'reset' });
      throw err;
    } finally {
      cache.loading = null;
      if (cache.again) {
        // The stream reconnected while this request was in flight; its page may predate what
        // was missed. Fetch once more (errors surface through cache.error as usual).
        cache.again = false;
        if (caches.get(key) === cache) loadLatest(key, { force: true }).catch(() => {});
      }
    }
    return cache;
  })();
  return cache.loading;
}

let replaying = false;

function replayPending(cache) {
  const events = cache.pending;
  cache.pending = [];
  replaying = true;
  try {
    replayEvents(cache, events);
  } finally {
    replaying = false;
  }
}

function replayEvents(cache, events) {
  for (const [type, data] of events) {
    if (type === 'created') {
      // Already in the page: the page was read after the message was created, so it is at
      // least as new as this event.
      if (data.message && !cache.byId.has(data.message.id)) onCreated(data);
    } else if (type === 'updated') {
      onUpdated(data);
    } else if (type === 'deleted') {
      onDeleted(data);
    } else if (Number.isInteger(data.offset)) {
      onDelta(data); // stitch() drops whatever the page already contains
    }
    // A delta without an offset (older server) cannot be replayed safely: the page may or
    // may not contain it. message.updated at the end of the stream heals the text.
  }
}

/** While a page is being fetched, remember the event so it can be replayed on top of it. */
function remember(cache, type, data) {
  if (cache.loading && !replaying) cache.pending.push([type, data]);
}

/** Load the page before the oldest loaded message. Resolves with the prepended messages. */
export function loadOlder(programId) {
  const key = Number(programId);
  const cache = timeline(key);
  if (!cache.loaded || !cache.hasMore || !cache.list.length) return Promise.resolve([]);
  if (cache.loadingOlder) return cache.loadingOlder;
  const mine = (async () => {
    try {
      const before = cache.list[0].id;
      const res = await api.get(withQuery(`/api/programs/${key}/messages`, { before, limit: PAGE }));
      if (cache.loadingOlder !== mine) return [];
      const fresh = (Array.isArray(res?.messages) ? res.messages : [])
        .filter((m) => !cache.byId.has(m.id))
        .sort((a, b) => a.id - b.id);
      cache.list = fresh.concat(cache.list);
      for (const m of fresh) cache.byId.set(m.id, m);
      cache.hasMore = Boolean(res?.has_more);
      emit('timeline', { programId: key, type: 'prepend', messages: fresh });
      return fresh;
    } finally {
      if (cache.loadingOlder === mine) cache.loadingOlder = null;
    }
  })();
  cache.loadingOlder = mine;
  return mine;
}

/** Forget a program's timeline (after reset / delete). */
export function dropTimeline(programId) {
  const cache = caches.get(Number(programId));
  if (cache) {
    clearTimeout(cache.healTimer);
    cache.healTimer = 0;
    cache.pending = [];
    cache.held.clear();
    cache.dead.clear();
  }
  caches.delete(Number(programId));
}

/** Add a message we got from a POST response; the SSE echo is deduplicated by id. */
export function addLocal(message) {
  if (!message || message.id == null) return;
  onCreated({ message });
}

function onCreated(data) {
  const message = data?.message;
  if (!message) return;
  const cache = caches.get(message.program_id);
  if (!cache) return;
  remember(cache, 'created', data);
  if (!cache.loaded) return;
  if (cache.byId.has(message.id)) {
    applyUpdated(cache, message);
    return;
  }
  insertSorted(cache, message);
  emit('timeline', { programId: message.program_id, type: 'append', message });
}

function onUpdated(data) {
  const message = data?.message;
  if (!message) return;
  const cache = caches.get(message.program_id);
  if (!cache) return;
  remember(cache, 'updated', data);
  if (!cache.loaded) return;
  applyUpdated(cache, message);
}

function applyUpdated(cache, message) {
  // The full message supersedes any deltas still waiting for it.
  if (!message.streaming) {
    cache.held.delete(message.id);
    cache.dead.delete(message.id);
    if (!cache.held.size) cache.healTries = 0;
  }
  const index = cache.list.findIndex((m) => m.id === message.id);
  if (index === -1) {
    // An update for something older than the loaded window is ignored; anything newer is a
    // message whose "created" we missed.
    if (!cache.list.length || message.id > cache.list[0].id) {
      insertSorted(cache, message);
      emit('timeline', { programId: message.program_id, type: 'append', message });
    }
    return;
  }
  cache.list[index] = message;
  cache.byId.set(message.id, message);
  emit('timeline', { programId: message.program_id, type: 'update', message });
}

function onDelta(data) {
  const cache = caches.get(data.program_id);
  if (!cache) return;
  remember(cache, 'delta', data);
  if (!cache.loaded) return;
  const key = data.program_id;
  const field = data.field === 'reasoning' ? 'reasoning' : 'content';
  const text = data.text || '';
  const hasOffset = Number.isInteger(data.offset);
  if (cache.dead.has(data.message_id)) return;
  const message = cache.byId.get(data.message_id);
  const hold = () => {
    if (!cache.held.has(data.message_id)) cache.held.set(data.message_id, []);
    cache.held.get(data.message_id).push({ field, offset: data.offset, text });
    scheduleHeal(key, cache);
  };
  if (!message) {
    // A delta for a message we never saw. If it is newer than everything loaded and says where
    // it belongs, fetch the message and join the text; otherwise it is dropped, and
    // message.updated at the end of the stream carries the full text.
    const newest = cache.list.length ? cache.list[cache.list.length - 1].id : 0;
    if (hasOffset && data.message_id > newest) hold();
    return;
  }
  if (!hasOffset) {
    // Older server: no way to detect a gap, append as it comes.
    message[field] = (message[field] || '') + text;
    message.streaming = true;
    emit('timeline', { programId: key, type: 'delta', message, field });
    return;
  }
  // Deltas already waiting for this message must be joined first, in order.
  if (cache.held.has(message.id)) {
    hold();
    return;
  }
  const joined = stitch(message[field], data.offset, text);
  if (joined == null) {
    // Text between what we hold and this chunk is missing (the page was loaded mid-stream, or
    // events were lost). Appending would leave a hole in the middle: keep the chunk and
    // refetch the message instead.
    hold();
    return;
  }
  const grew = joined !== (message[field] || '');
  message[field] = joined;
  if (!grew && message.streaming) return; // a chunk we already had
  message.streaming = true;
  emit('timeline', { programId: key, type: 'delta', message, field });
}

/** message.deleted {program_id, message_id}: a streamed bubble that turned out to be empty. */
function onDeleted(data) {
  const cache = caches.get(data?.program_id);
  if (!cache) return;
  remember(cache, 'deleted', data);
  if (!cache.loaded) return;
  const id = data.message_id;
  cache.held.delete(id);
  cache.dead.delete(id);
  if (!cache.byId.has(id)) return;
  cache.byId.delete(id);
  const index = cache.list.findIndex((m) => m.id === id);
  if (index !== -1) cache.list.splice(index, 1);
  emit('timeline', { programId: data.program_id, type: 'remove', messageId: id });
}

on('message.created', onCreated);
on('message.deleted', onDeleted);
on('message.updated', onUpdated);
on('message.delta', onDelta);
on('program.deleted', (id) => dropTimeline(id));
on('storage', ({ programs }) => {
  // A clean-up has emptied pictures and shortened tool cards, anywhere in these conversations: load them again.
  for (const programId of programs) {
    const cache = caches.get(Number(programId));
    if (!cache) continue;
    cache.list = [];
    cache.byId = new Map();
    cache.loaded = false;
    cache.loadingOlder = null; // a page that is still on its way does not fit what is loaded next
    if (cache.loading) cache.again = true; // its page may have been read before
    emit('timeline', { programId: Number(programId), type: 'stale' });
  }
});
on('resync', () => {
  // The stream dropped: anything cached may have missed events. Mark everything stale; the
  // visible chat reloads itself, hidden ones reload when opened.
  for (const [programId, cache] of caches) {
    cache.loaded = false;
    cache.stale = true;
    // A page already on its way may have been read before the stream came back.
    if (cache.loading) cache.again = true;
    emit('timeline', { programId, type: 'stale' });
  }
});
