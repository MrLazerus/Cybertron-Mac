"""Alerts and approvals on a paired phone (SPEC section 13.9).

This is the part that lives in Cybertron. An app pairs with it (devices.py), shows the alerts, and sends back approve, deny
or stop. An answer goes the same way as a click in the browser, through ``Runtime.resolve_approval``, and is checked in the
same places. A phone can do less than the browser: it cannot allow a tool for good, change a setting, give a program work,
or switch the kill switch off.

No hosted service is involved: the app holds a stream open, or asks from time to time.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
import secrets
from typing import Any

from aiohttp import web

from .. import serialize
from ..api_util import ApiError, as_str, json_response, path_int, read_json, runtime_call
from . import Feature
from .redact import clip
from .rule_text import tidy

MARKER = re.compile(r"\[secret (?:[\w.-]+ )?hidden")          # the value was taken out before the card was stored

log = logging.getLogger("cybertron.admin.phones")

KEEP_ALERTS = 200
MAX_STREAMS = 20
PING_SECONDS = 25
ARGS_CHARS = 3000
ENDED = {"done": ("finished", "%s has finished"), "error": ("failed", "%s has failed"), "max_steps": ("stopped", "%s stopped at its step limit")}


class Phones(Feature):
    name = "phones"

    def __init__(self, admin: Any):
        super().__init__(admin)
        self._alerts: list[dict] = []           # newest last; only in memory, a phone asks for what is open
        self._next = 1
        self._era = secrets.token_hex(4)        # the numbers begin anew with each start of the server
        self._nonces: dict[int, str] = {}       # approval -> what an answer must quote
        self._streams: dict[int, tuple[int, asyncio.Queue]] = {}
        self._stream_id = 0
        add = admin.devices.add_route
        add("GET", "/v1/alerts", self._get_alerts)
        add("GET", "/v1/stream", self._stream)
        add("POST", r"/v1/approvals/{id:\d+}", self._answer)
        add("POST", r"/v1/programs/{id:\d+}/stop", self._stop)
        add("POST", "/v1/kill", self._kill)
        add("POST", "/v1/unpair", self._unpair)

    async def start(self) -> None:
        self.ctx.events.taps.append(self._tap)

    # -- what is worth an alert -----------------------------------------------------------------------
    def _tap(self, event: str, data: dict) -> None:
        """Approvals come from the same events that the browser gets."""
        approval = data.get("approval") if event.startswith("approval.") else None
        if not isinstance(approval, dict):
            return
        if event == "approval.resolved" or approval.get("status") != "pending":
            self._nonces.pop(approval["id"], None)
            self._alert("resolved", approval.get("program_id"), "", approval_id=approval["id"], status=approval.get("status"))
        else:
            self._nonces[approval["id"]] = secrets.token_urlsafe(16)        # never one of an older question: numbers can come again
            self._alert("approval", approval.get("program_id"), "%s asks for your approval" % self._name(approval.get("program_id")),
                        approval=self._approval(approval))

    def run_ended(self, run: dict) -> None:
        kind, text = ENDED.get(run.get("outcome") or "", ("", ""))
        if kind:
            self._alert(kind, run["program_id"], text % self._name(run["program_id"]), run_id=run["run_id"])

    def _name(self, program_id: Any) -> str:
        row = self.db.one("SELECT name FROM programs WHERE id=?", (program_id,))
        return row["name"] if row else "A program"

    def _alert(self, kind: str, program_id: Any, title: str, **more: Any) -> None:
        alert = {"id": self._next, "kind": kind, "at": serialize.now_iso(), "program_id": program_id, "program": self._name(program_id), "title": title, **more}
        self._next += 1
        self._alerts = [*self._alerts, alert][-KEEP_ALERTS:]
        for _, queue in self._streams.values():
            if queue.qsize() < KEEP_ALERTS:
                queue.put_nowait(alert)

    def _approval(self, approval: dict) -> dict:
        """What is asked, without secrets, and short enough for a phone. ``cut``: not everything is shown, and only the browser
        can approve. That is so too when something was hidden: it need not have been a secret. And for a GPU job, whose card
        (time, memory, warnings) is not sent to the phone."""
        whole = approval.get("args") or {}
        args = self.admin.redactor.value(whole)
        text = clip(args, ARGS_CHARS)
        number = approval["id"]
        nonce = self._nonces.setdefault(number, secrets.token_urlsafe(16))
        rule = approval.get("rule")
        return {"id": number, "program_id": approval.get("program_id"), "program": self._name(approval.get("program_id")), "tool": approval.get("tool"),
                "args": serialize.loads(text, {}), "cut": bool(approval.get("gpu") or approval.get("code")) or args != whole or bool(MARKER.search(json.dumps(whole, ensure_ascii=False, default=str))) or len(json.dumps(args, ensure_ascii=False, default=str)) > ARGS_CHARS,
                "why": self.admin.redactor.text(rule.get("text") or "") if isinstance(rule, dict) else "", "created_at": approval.get("created_at"), "nonce": nonce}

    def _open_approvals(self) -> list[dict]:
        rows = self.db.q("SELECT * FROM approvals WHERE status='pending' ORDER BY id LIMIT 100")
        return [self._approval(serialize.approval(row)) for row in serialize.attach_origins(self.db, rows)]

    # -- the routes of the phone -------------------------------------------------------------------------
    async def _get_alerts(self, request: web.Request) -> web.Response:
        """``?after=<cursor>``: only what is new. Everything that waits for an answer is always there."""
        self.admin.devices.authenticate(request, "phone")
        era, _, last = request.query.get("after", "").partition("-")
        after = int(last) if era == self._era and re.fullmatch(r"[0-9]{1,15}", last) else 0
        programs = [{"id": p["id"], "name": p["name"], "working": self.working(p["id"])} for p in self.db.q("SELECT id, name FROM programs ORDER BY id")]
        return json_response({"cursor": self._cursor(), "alerts": [a for a in self._alerts if a["id"] > after], "approvals": self._open_approvals(),
                              "programs": programs, "kill": bool(getattr(self.ctx.runtime, "kill", False))})

    def _cursor(self) -> str:
        return "%s-%d" % (self._era, self._next - 1)

    def working(self, program_id: int) -> bool:
        ask = getattr(self.ctx.runtime, "is_working", None)
        return bool(ask is not None and ask(program_id))

    async def _stream(self, request: web.Request) -> web.StreamResponse:
        """Server-sent events: one ``alert`` for each new alert. The phone asks for /v1/alerts first, and after a break."""
        device = self.admin.devices.authenticate(request, "phone")
        if len(self._streams) >= MAX_STREAMS:
            raise ApiError(503, "Too many phones are connected.")
        self._stream_id += 1
        number, queue = self._stream_id, asyncio.Queue()
        self._streams[number] = (device["id"], queue)
        try:
            answer = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store"})
            await answer.prepare(request)
            await answer.write(b": connected\n\n")
            quiet = 0
            while request.transport is not None and not request.transport.is_closing():
                try:
                    alert = await asyncio.wait_for(queue.get(), 1.0)
                except asyncio.TimeoutError:
                    quiet += 1
                    if quiet >= PING_SECONDS:
                        quiet = 0
                        await answer.write(b": still here\n\n")
                        self.admin.devices.authenticate(request, "phone")
                    continue
                if alert is None:
                    break
                await answer.write(("id: %s-%d\nevent: alert\ndata: %s\n\n" % (self._era, alert["id"], json.dumps(alert, ensure_ascii=False))).encode("utf-8"))
        except (ConnectionResetError, ApiError):
            pass
        finally:
            self._streams.pop(number, None)
        return answer

    def device_gone(self, device_id: int | None) -> None:
        for owner, queue in list(self._streams.values()):
            if device_id is None or owner == device_id:
                queue.put_nowait(None)

    def _log(self, device: dict, action: str, text: str, **detail: Any) -> None:
        self.admin.log("phone:%s" % tidy(device["name"]), "phones." + action, {"device": device["id"], **detail})
        self.admin.note("phone", run_id=None, program_id=detail.get("program_id"), device_id=device["id"], what=action, actor="phone", text=text)

    async def _answer(self, request: web.Request) -> web.Response:
        device = self.admin.devices.authenticate(request, "phone")
        body = await read_json(request)
        decision = as_str(body, "decision", max_len=10, required=True)
        nonce = as_str(body, "nonce", max_len=60, required=True)
        if decision not in ("approve", "deny"):
            raise ApiError(400, "decision must be approve or deny")
        if body.get("always"):
            raise ApiError(403, "A phone can only answer this one question. Use the browser to allow a tool for good.")
        number = path_int(request, "id")
        row = self.db.one("SELECT * FROM approvals WHERE id=?", (number,))
        if row is None:
            raise ApiError(404, "There is no such question.")
        if row["status"] != "pending":
            raise ApiError(409, "This was already answered: %s." % row["status"], code="answered")
        if not hmac.compare_digest(nonce.encode(), self._nonces.get(number, "").encode()):
            raise ApiError(409, "This answer does not belong to what is asked now. Load the alerts again.", code="stale")
        if decision == "approve" and self._approval(serialize.approval(*serialize.attach_origins(self.db, [row])))["cut"]:
            raise ApiError(403, "This is too long for a phone, or a part of it is hidden. Look at all of it in the browser.", code="too_long")
        if self.ctx.code.owns(row):             # of the coding agent: its warnings only fit in the browser, so this is a no ("cut")
            self.ctx.code.resolve(row, decision, False)
        else:
            await runtime_call(self.ctx.runtime.resolve_approval(number, decision), "approval")
        self._nonces.pop(number, None)
        self._log(device, decision, "%s on the phone %s: %s" % ("Approved" if decision == "approve" else "Denied", device["name"], row["tool"]),
                  approval=number, program_id=row["program_id"], tool=row["tool"])
        return json_response({"ok": True})

    async def _stop(self, request: web.Request) -> web.Response:
        device = self.admin.devices.authenticate(request, "phone")
        number = path_int(request, "id")
        if self.db.one("SELECT id FROM programs WHERE id=?", (number,)) is None:
            raise ApiError(404, "There is no such program.")
        await runtime_call(self.ctx.runtime.stop(number), "stop")
        self._log(device, "stop", "Stopped from the phone %s" % device["name"], program_id=number)
        return json_response({"ok": True})

    async def _kill(self, request: web.Request) -> web.Response:
        """Only on. Switching it off lets programs work again, and that wants a look at the whole page."""
        device = self.admin.devices.authenticate(request, "phone")
        await runtime_call(self.ctx.runtime.set_kill(True), "kill")
        self._log(device, "kill", "Everything was stopped from the phone %s" % device["name"])
        return json_response({"ok": True, "kill": True})

    async def _unpair(self, request: web.Request) -> web.Response:
        device = self.admin.devices.authenticate(request, "", waiting=True)
        self.admin.devices.remove(device, "device:%d" % device["id"])
        return json_response({"ok": True})

    # -- the page ------------------------------------------------------------------------------------
    def routes(self, router: Any) -> None:
        router.add_post(r"/api/admin/phones/{id:\d+}/test", self._test)

    async def _test(self, request: web.Request) -> web.Response:
        device = self.admin.devices.device(path_int(request, "id"))
        if device is None or device["kind"] != "phone":
            raise ApiError(404, "This phone is not paired any more.")
        alert = {"id": self._next, "kind": "test", "at": serialize.now_iso(), "program_id": None, "program": "", "title": "This is a test from Cybertron"}
        self._next += 1
        open_now = [queue for owner, queue in self._streams.values() if owner == device["id"]]
        for queue in open_now:
            queue.put_nowait(alert)
        return json_response({"sent": bool(open_now), "online": self.admin.devices.online(device["id"])})
