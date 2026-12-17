// SSE client for /api/events (SPEC §4.4).
//
// Uses fetch + a small parser instead of EventSource so that it can
//   - see the 15 s heartbeat comments and detect a silently dead connection,
//   - tell a 401 (session gone) from a network drop,
//   - control its own reconnect backoff.
// After every (re)connect the owner is told through onOpen so it can resync via /api/state.

import { authHeaders } from './api.js';

const HEARTBEAT_TIMEOUT_MS = 40000; // server heartbeats every 15 s
const BACKOFF_MIN_MS = 1000;
const BACKOFF_MAX_MS = 15000;

/**
 * Incremental text/event-stream parser. feed(chunk) may be called with arbitrary splits.
 * onEvent(type, dataString) fires per dispatched event; onComment() per comment line.
 */
export function createSseParser(onEvent, onComment = () => {}) {
  let buffer = '';
  let type = '';
  let data = [];

  function line(text) {
    if (text === '') {
      if (data.length) onEvent(type || 'message', data.join('\n'));
      type = '';
      data = [];
      return;
    }
    if (text.startsWith(':')) {
      onComment(text.slice(1));
      return;
    }
    const colon = text.indexOf(':');
    const field = colon === -1 ? text : text.slice(0, colon);
    let value = colon === -1 ? '' : text.slice(colon + 1);
    if (value.startsWith(' ')) value = value.slice(1);
    if (field === 'event') type = value;
    else if (field === 'data') data.push(value);
  }

  return function feed(chunk) {
    buffer += chunk;
    let start = 0;
    for (;;) {
      const nl = buffer.indexOf('\n', start);
      if (nl === -1) break;
      let text = buffer.slice(start, nl);
      if (text.endsWith('\r')) text = text.slice(0, -1);
      line(text);
      start = nl + 1;
    }
    buffer = buffer.slice(start);
  };
}

export class EventStream {
  /**
   * handlers: onEvent(type, data), onOpen(isReconnect), onState('connecting'|'live'|'offline'),
   * onUnauthorized()
   */
  constructor(url, handlers) {
    this.url = url;
    this.handlers = handlers;
    this.running = false;
    this.abort = null;
    this.retryTimer = 0;
    this.watchdog = 0;
    this.backoff = BACKOFF_MIN_MS;
    this.everOpened = false;
    this.state = 'connecting';
    this.kick = this.kick.bind(this);
  }

  start() {
    if (this.running) return;
    this.running = true;
    window.addEventListener('online', this.kick);
    document.addEventListener('visibilitychange', this.kick);
    this.connect();
  }

  stop() {
    this.running = false;
    window.removeEventListener('online', this.kick);
    document.removeEventListener('visibilitychange', this.kick);
    window.clearTimeout(this.retryTimer);
    window.clearTimeout(this.watchdog);
    if (this.abort) this.abort.abort();
  }

  /** Retry immediately when the tab becomes visible or the network returns. */
  kick() {
    if (!this.running || this.state !== 'offline') return;
    if (document.visibilityState === 'hidden') return;
    window.clearTimeout(this.retryTimer);
    this.backoff = BACKOFF_MIN_MS;
    this.connect();
  }

  setState(state) {
    if (this.state === state) return;
    this.state = state;
    this.handlers.onState?.(state);
  }

  armWatchdog() {
    window.clearTimeout(this.watchdog);
    this.watchdog = window.setTimeout(() => {
      if (this.abort) this.abort.abort();
    }, HEARTBEAT_TIMEOUT_MS);
  }

  scheduleRetry() {
    window.clearTimeout(this.watchdog);
    if (!this.running) return;
    this.setState('offline');
    const delay = this.backoff * (0.75 + Math.random() * 0.5);
    this.backoff = Math.min(BACKOFF_MAX_MS, this.backoff * 2);
    window.clearTimeout(this.retryTimer);
    this.retryTimer = window.setTimeout(() => this.connect(), delay);
  }

  async connect() {
    if (!this.running) return;
    if (this.abort) this.abort.abort();
    const abort = new AbortController();
    this.abort = abort;
    if (this.state !== 'offline') this.setState('connecting');
    try {
      const res = await fetch(this.url, {
        headers: { Accept: 'text/event-stream', ...authHeaders() },
        credentials: 'same-origin',
        cache: 'no-store',
        signal: abort.signal,
      });
      if (res.status === 401) {
        this.running = false;
        this.handlers.onUnauthorized?.();
        return;
      }
      if (!res.ok || !res.body) throw new Error(`event stream HTTP ${res.status}`);

      const isReconnect = this.everOpened;
      this.everOpened = true;
      this.backoff = BACKOFF_MIN_MS;
      this.setState('live');
      this.armWatchdog();
      this.handlers.onOpen?.(isReconnect);

      const parser = createSseParser((type, raw) => {
        let data;
        try {
          data = JSON.parse(raw);
        } catch {
          return; // not ours; ignore malformed frames
        }
        try {
          this.handlers.onEvent?.(type, data);
        } catch (err) {
          console.error('event handler failed', type, err);
        }
      });
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        this.armWatchdog();
        parser(decoder.decode(value, { stream: true }));
      }
    } catch (err) {
      if (!this.running) return;
      if (abort !== this.abort) return; // superseded by a newer connect()
    }
    if (abort === this.abort) this.scheduleRetry();
  }
}
