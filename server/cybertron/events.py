"""In-process event bus feeding the SSE stream (SPEC 4.4).

``publish(type, data)`` is synchronous and cheap: it encodes the frame once and drops it into
every subscriber's queue. A subscriber that falls too far behind is disconnected (its browser
reconnects and reloads state) rather than letting the queue grow without bound.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable

log = logging.getLogger("cybertron.events")

MAX_QUEUE = 4000
_CLOSE = None  # sentinel placed in a queue to end the stream


def encode_frame(event_type: str, data: Any) -> bytes:
    payload = json.dumps(data, separators=(",", ":"), ensure_ascii=False, default=str)
    # json.dumps never emits raw newlines, so one data: line is always enough.
    return f"event: {event_type}\ndata: {payload}\n\n".encode("utf-8")


class Subscription:
    def __init__(self) -> None:
        self.queue: asyncio.Queue = asyncio.Queue()
        self.closed = False

    async def get(self, timeout: float) -> bytes | None:
        """Next frame; raises asyncio.TimeoutError after ``timeout`` s; None when closed."""
        return await asyncio.wait_for(self.queue.get(), timeout)

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.queue.put_nowait(_CLOSE)


class EventBus:
    def __init__(self) -> None:
        self._subs: set[Subscription] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        # Called with (type, data) in place. Not a subscriber: those are the open pages, and are counted as such.
        self.taps: list[Callable[[str, dict], None]] = []

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Remember the server loop so publish() also works from worker threads."""
        self._loop = loop

    @property
    def subscriber_count(self) -> int:
        return len(self._subs)

    def subscribe(self) -> Subscription:
        sub = Subscription()
        self._subs.add(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        self._subs.discard(sub)

    def publish(self, event_type: str, data: dict | None = None) -> None:
        for tap in self.taps:
            try:
                tap(event_type, data or {})
            except Exception:
                log.exception("a listener failed for %s", event_type)
        try:
            frame = encode_frame(event_type, data if data is not None else {})
        except (TypeError, ValueError):
            log.exception("could not encode event %s", event_type)
            return
        loop = self._loop
        if loop is not None and not _in_loop(loop):
            loop.call_soon_threadsafe(self._fanout, frame)
        else:
            self._fanout(frame)

    def _fanout(self, frame: bytes) -> None:
        for sub in list(self._subs):
            if sub.closed:
                continue
            if sub.queue.qsize() >= MAX_QUEUE:
                log.warning("dropping slow event subscriber")
                self._subs.discard(sub)
                sub.close()
                continue
            sub.queue.put_nowait(frame)

    def close(self) -> None:
        for sub in list(self._subs):
            sub.close()
        self._subs.clear()


def _in_loop(loop: asyncio.AbstractEventLoop) -> bool:
    try:
        return asyncio.get_running_loop() is loop
    except RuntimeError:
        return False
