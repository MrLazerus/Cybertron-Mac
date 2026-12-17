"""Minimal Chrome DevTools Protocol client over an aiohttp websocket.

One browser-level connection; page targets are driven through flat sessions
(Target.attachToTarget flatten=true), so every message may carry a sessionId."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Awaitable, Callable

import aiohttp

log = logging.getLogger("programd.cdp")

EventHandler = Callable[[str, dict, "str | None"], "Awaitable[None] | None"]


class CDPError(Exception):
    """The browser answered a command with an error."""

    def __init__(self, method: str, message: str, code: int | None = None):
        super().__init__(f"{method}: {message}")
        self.method = method
        self.message = message
        self.code = code


class CDPClosed(Exception):
    """The connection to the browser is gone (browser closed or crashed)."""


class CDPTimeout(Exception):
    """No answer to a command in time."""


class CDPConnection:
    def __init__(self, ws_url: str):
        self.ws_url = ws_url
        self._http: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._reader: asyncio.Task | None = None
        self._next_id = 0
        self._pending: dict[int, tuple[asyncio.Future, str]] = {}
        self._handlers: list[EventHandler] = []
        self._waiters: list[tuple[Callable[[str, dict, str | None], bool], asyncio.Future]] = []
        self._tasks: set[asyncio.Task] = set()
        self.closed = False

    async def connect(self, timeout: float = 10.0) -> None:
        self._http = aiohttp.ClientSession()
        try:
            self._ws = await self._http.ws_connect(
                self.ws_url, max_msg_size=0, heartbeat=None, timeout=timeout, autoping=True)
        except BaseException:                          # incl. cancellation: do not leak the session
            await self._http.close()
            self._http = None
            raise
        self._reader = asyncio.create_task(self._read_loop(), name="cdp-reader")

    @property
    def alive(self) -> bool:
        return not self.closed and self._ws is not None and not self._ws.closed

    def on_event(self, handler: EventHandler) -> None:
        self._handlers.append(handler)

    async def send(self, method: str, params: dict | None = None, session_id: str | None = None,
                   timeout: float = 30.0) -> dict:
        if not self.alive:
            raise CDPClosed("browser connection is closed")
        self._next_id += 1
        msg_id = self._next_id
        payload: dict = {"id": msg_id, "method": method}
        if params:
            payload["params"] = params
        if session_id:
            payload["sessionId"] = session_id
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[msg_id] = (fut, method)
        try:
            assert self._ws is not None
            await self._ws.send_str(json.dumps(payload))
        except (ConnectionError, aiohttp.ClientError, RuntimeError) as exc:
            self._pending.pop(msg_id, None)
            self._mark_closed()
            raise CDPClosed(f"browser connection lost: {exc}") from exc
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            raise CDPTimeout(f"{method} got no answer within {timeout:g} s") from None
        finally:
            self._pending.pop(msg_id, None)

    def wait_event(self, predicate: Callable[[str, dict, str | None], bool]) -> asyncio.Future:
        """Future resolved with (method, params) of the first event matching predicate.
        Cancel it when no longer needed."""
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        entry = (predicate, fut)
        self._waiters.append(entry)

        def _cleanup(_f: asyncio.Future) -> None:
            with contextlib.suppress(ValueError):
                self._waiters.remove(entry)

        fut.add_done_callback(_cleanup)
        return fut

    async def _read_loop(self) -> None:
        assert self._ws is not None
        try:
            async for msg in self._ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                        break
                    continue
                try:
                    data = json.loads(msg.data)
                except ValueError:
                    continue
                if "id" in data:
                    entry = self._pending.get(data["id"])
                    if not entry:
                        continue
                    fut, method = entry
                    if fut.done():
                        continue
                    if "error" in data:
                        err = data["error"] or {}
                        fut.set_exception(CDPError(method, str(err.get("message", "error")), err.get("code")))
                    else:
                        fut.set_result(data.get("result") or {})
                elif "method" in data:
                    self._dispatch(data["method"], data.get("params") or {}, data.get("sessionId"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:                       # noqa: BLE001 - connection level failure
            log.info("cdp read loop ended: %s", exc)
        finally:
            self._mark_closed()

    def _dispatch(self, method: str, params: dict, session_id: str | None) -> None:
        for predicate, fut in list(self._waiters):
            if fut.done():
                continue
            try:
                if predicate(method, params, session_id):
                    fut.set_result((method, params))
            except Exception:                          # noqa: BLE001
                log.exception("event predicate failed")
        for handler in list(self._handlers):
            try:
                res = handler(method, params, session_id)
                if asyncio.iscoroutine(res):
                    # never block the read loop: handlers may send commands themselves
                    task = asyncio.create_task(res)
                    self._tasks.add(task)
                    task.add_done_callback(self._task_done)
            except Exception:                          # noqa: BLE001
                log.exception("event handler failed for %s", method)

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            exc = task.exception()
            if not isinstance(exc, (CDPClosed, CDPError, CDPTimeout)):
                log.warning("event task failed: %r", exc)

    def _mark_closed(self) -> None:
        if self.closed:
            return
        self.closed = True
        for fut, _method in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(CDPClosed("browser connection closed"))
        self._pending.clear()
        for _pred, fut in list(self._waiters):
            if not fut.done():
                fut.set_exception(CDPClosed("browser connection closed"))

    async def close(self) -> None:
        self._mark_closed()
        for task in list(self._tasks):
            task.cancel()
        if self._reader and not self._reader.done() and self._reader is not asyncio.current_task():
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
        if self._http is not None:
            with contextlib.suppress(Exception):
                await self._http.close()
        self._ws = None
        self._http = None
