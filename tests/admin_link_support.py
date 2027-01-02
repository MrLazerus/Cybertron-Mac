"""Another device that talks to the encrypted listener on 127.0.0.1 (no test cases here)."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import aiohttp


async def open_link(case) -> None:
    """Switch the listener on, on a free port. ``case``: a RuntimeCase."""
    devices = case.admin.devices
    devices.host, devices.port = "127.0.0.1", 0
    link = (await case.call("PUT", "/api/admin/devices/settings", {"on": True, "address": "127.0.0.1"}))["link"]
    case.assertTrue(link["running"], link)


class Device:
    """Knows what the pairing link says, and compares the certificate before it sends anything."""

    def __init__(self, case, link: str):
        values = {key: value[0] for key, value in parse_qs(urlsplit(link).query).items()}
        self.base = "https://%s:%s" % (values["address"], values["port"])
        self.code, self.kind = values["code"], values["kind"]
        self.pin = aiohttp.Fingerprint(bytes.fromhex(values["certificate"]))
        self.token = ""
        self.session = aiohttp.ClientSession()
        case.addAsyncCleanup(self.session.close)

    def open(self, method: str, path: str, body=None, token: str | None = None, **more):
        token = self.token if token is None else token
        return self.session.request(method, self.base + path, json=body, ssl=self.pin, headers={"Authorization": "Bearer " + token} if token else {}, **more)

    async def call(self, method: str, path: str, body=None, expect: int = 200, **more) -> dict:
        async with self.open(method, path, body, **more) as answer:
            text = await answer.text()
            assert answer.status == expect, "%s %s -> %s %s" % (method, path, answer.status, text[:300])
            return await answer.json()

    async def pair(self, name: str = "My phone", expect: int = 201) -> dict:
        answer = await self.call("POST", "/v1/pair", {"kind": self.kind, "code": self.code, "name": name}, expect=expect)
        self.token = answer.get("token", self.token)
        return answer


async def paired(case, kind: str = "phone", name: str = "My phone") -> tuple[Device, int]:
    """(device, number), confirmed by the user."""
    if case.admin.devices._runner is None:
        await open_link(case)
    device = Device(case, (await case.call("POST", "/api/admin/devices/code", {"kind": kind}, expect=201))["link"])
    number = (await device.pair(name))["device_id"]
    await case.call("POST", "/api/admin/devices/%d/confirm" % number, {})
    return device, number
