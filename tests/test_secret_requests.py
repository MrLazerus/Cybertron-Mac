"""``secret_http_request`` (server/cybertron/secret_requests.py) and "Keep the secrets from the program" of a resource:
in the real server with the real runtime, and a web server on this machine that stands for the service."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import secrets
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_mcp_runtime as real  # noqa: E402 - the real runtime in the real app
import test_runtime_support as S  # noqa: E402

from cybertron import api_resources, portguard, prompt, secret_requests, teams  # noqa: E402

TOOL = secret_requests.NAME


def fake_key() -> str:
    """Looks like no provider's key, and is another one in each run."""
    return "zz" + secrets.token_urlsafe(24)


class Case(real.Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.key, self.seen, self.answer = fake_key(), [], None
        self.service = await self.start()
        self.base = str(self.service.make_url("")).rstrip("/")
        # The service of the tests is on this machine, where no request may go otherwise (AddressTests).
        patcher = mock.patch.object(secret_requests, "refused_address", lambda program, address, port: "")
        patcher.start()
        self.addCleanup(patcher.stop)

    async def start(self):
        async def handle(request):
            self.seen.append(SimpleNamespace(method=request.method, path=request.path_qs, headers=request.headers.copy(),
                                             body=await request.text()))
            return self.answer(request) if self.answer else web.json_response({"ok": True})
        app = web.Application()
        app.router.add_route("*", "/{rest:.*}", handle)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        return server

    def shop(self, **over):
        return {"name": "Shop", "kind": "api", "location": self.base + "/v1", "delivery": "server", "env": {"SHOP_KEY": self.key}, **over}

    async def ask(self, auth=None, resource="Shop", url="/v1/items", wait=True, **more):
        self.stub.script += [{"tool_calls": [S.tool_call(TOOL, {
            "resource": resource, "url": url, "auth": auth or {"type": "bearer", "variable": "SHOP_KEY"}, **more}, "c" + secrets.token_hex(4))]},
            {"content": "done"}]
        await self.say(wait=wait)
        return (await self.tools())[-1] if wait else None

    def env_text(self, program=None):
        return api_resources.program_env_text(self.ctx, (program or self.program)["id"])

    def everything_stored(self):
        out = []
        for table in ("messages", "history", "approvals", "audit", "runs", "programs"):
            out += [json.dumps({k: v for k, v in row.items() if not isinstance(v, bytes)}, default=str) for row in self.ctx.db.q("SELECT * FROM " + table)]
        return "\n".join(out)


class RequestTests(Case):
    async def test_the_service_gets_the_secret_and_the_program_does_not(self):
        await self.put(self.shop())
        self.answer = lambda request: web.json_response({"you sent": request.headers["Authorization"], "n": 1},
                                                        headers={"Set-Cookie": "a=b", "X-Request-Id": "r1"})
        tool = await self.ask()
        self.assertEqual(tool["status"], "ok", tool)
        self.assertEqual(self.seen[0].headers["Authorization"], "Bearer " + self.key)
        self.assertEqual((self.seen[0].method, self.seen[0].path), ("GET", "/v1/items"))
        self.assertIn("HTTP 200", tool["result"])
        self.assertIn('"n": 1', tool["result"])
        self.assertIn("X-Request-Id: r1", tool["result"])
        self.assertNotIn("a=b", tool["result"])
        self.assertNotIn(self.key, json.dumps(self.stub.requests))
        self.assertNotIn(self.key, self.everything_stored())
        self.assertNotIn(self.key, self.env_text())
        entry = next(json.loads(e["detail"]) for e in await self.audit() if e["action"] == "tool." + TOOL)
        self.assertEqual((entry["resource"], entry["path"], entry["variables"]), ("Shop", "/v1/items", ["SHOP_KEY"]))

    async def test_every_way_to_put_it_in(self):
        await self.put(self.shop(env={"SHOP_KEY": self.key, "SHOP_USER": "ann"}))
        for auth, check in (
                ({"type": "header", "variable": "SHOP_KEY", "name": "X-Api-Key"}, lambda r: r.headers["X-Api-Key"] == self.key),
                ({"type": "header", "variable": "SHOP_KEY", "name": "Authorization", "prefix": "Token "},
                 lambda r: r.headers["Authorization"] == "Token " + self.key),
                ({"type": "query", "variable": "SHOP_KEY", "name": "key"}, lambda r: r.path == "/v1/items?a=1&key=" + self.key),
                ({"type": "basic", "variable": "SHOP_KEY", "username_variable": "SHOP_USER"},
                 lambda r: base64.b64decode(r.headers["Authorization"][6:]).decode() == "ann:" + self.key),
                ({"type": "basic", "variable": "SHOP_KEY", "username": "bob"},
                 lambda r: base64.b64decode(r.headers["Authorization"][6:]).decode() == "bob:" + self.key)):
            self.answer = lambda request: web.Response(text="%s %s" % (request.path_qs, dict(request.headers)))
            tool = await self.ask(auth, url=self.base + "/v1/items?a=1")
            self.assertEqual(tool["status"], "ok", tool)
            self.assertTrue(check(self.seen[-1]), auth)
            self.assertNotIn(self.key, tool["result"])
            self.assertNotIn(base64.b64encode(b"bob:" + self.key.encode()).decode(), tool["result"])

    async def test_a_short_secret_does_not_come_back_either(self):
        await self.put(self.shop(env={"SHOP_KEY": "q7x"}))
        self.answer = lambda request: web.Response(text="got " + request.headers["Authorization"])
        self.assertNotIn("q7x", (await self.ask())["result"])

    async def test_a_secret_that_is_sent_as_the_user_name_does_not_come_back(self):
        short = "q9" + secrets.token_hex(5)                     # too short to be looked for in other texts
        await self.put(self.shop(env={"SHOP_PASSWORD": short, "SHOP_USER": "annabel", "SHOP_KEY": self.key}))
        self.answer = lambda request: web.Response(status=401, text="unknown user '%s'" % base64.b64decode(
            request.headers["Authorization"][6:]).decode().partition(":")[0])
        for other in ({"variable": "SHOP_KEY"}, {"variable": "SHOP_USER"}):
            result = (await self.ask({"type": "basic", "username_variable": "SHOP_PASSWORD", **other}))["result"]
            self.assertIn("unknown user '[secret hidden]'", result)
        self.assertIn("annabel", (await self.ask({"type": "basic", "username_variable": "SHOP_USER", "variable": "SHOP_KEY"}))["result"])

    async def test_a_value_with_something_around_it(self):
        short = "q9" + secrets.token_hex(5)
        for stored in (short + " ", " " + short, "Token " + short):
            await self.put(self.shop(env={"SHOP_KEY": stored}))
            self.answer = lambda request: web.Response(text="bad key '%s'" % short)
            self.assertNotIn(short, (await self.ask({"type": "header", "name": "X-Key", "variable": "SHOP_KEY"}))["result"], stored[:1])

    async def test_it_does_not_come_back_written_in_another_way(self):
        key = "aB3/%s/x&y" % secrets.token_hex(6)
        await self.put(self.shop(env={"SHOP_KEY": key}))
        for write in (lambda: json.dumps({"bad": key}).replace("/", "\\/"), lambda: json.dumps({"bad": key}).replace("&", "\\u0026"),
                      lambda: "<b>%s</b>" % key.replace("&", "&amp;")):
            self.answer = lambda request: web.Response(text=write())
            result = (await self.ask())["result"]
            self.assertIn("hidden", result)
            self.assertNotIn(key[4:16], result)

    async def test_the_character_set_of_the_answer_cannot_disguise_it(self):
        await self.put(self.shop())
        for charset in ("utf-16-le", "cp037", "utf-7", "nonsense"):
            self.answer = lambda request: web.Response(body=b"key " + self.key.encode() + b" end!", headers={"Content-Type": "text/plain; charset=" + charset})
            self.assertIn("key [secret SHOP_KEY hidden] end!", (await self.ask())["result"], charset)
        self.answer = lambda request: web.Response(body="caf\u00e9".encode("latin-1"), headers={"Content-Type": "text/plain; charset=ISO-8859-1"})
        self.assertIn("caf\u00e9", (await self.ask())["result"])

    async def test_a_header_that_is_no_text_does_not_end_the_run(self):
        answer = SimpleNamespace(status=302, reason="Found", charset=None, headers={"Location": "/caf\udce9"})
        result = secret_requests._result(answer, b"x", True, str, str)
        self.assertIn("Location: /caf?", result["text"])
        result["text"].encode("utf-8")

    async def test_an_answer_that_is_cut_inside_the_secret(self):
        await self.put(self.shop())
        for rest in (3, 8, len(self.key) // 2, len(self.key) - 1):
            with mock.patch.object(secret_requests, "MAX_ANSWER", 20 * len(self.key) + rest):
                self.answer = lambda request: web.Response(text=self.key * 40)
                result = (await self.ask())["result"]
            self.assertIn("was cut", result)
            self.assertNotIn(self.key[:3], result)

    async def test_no_pieces_from_the_middle(self):
        await self.put(self.shop())
        for name in ("Range", "If-Range", "range"):
            tool = await self.ask(headers={name: "bytes=10-20"})
            self.assertEqual(tool["status"], "error")
            self.assertIn("cannot be set", tool["result"])
            tool = await self.ask({"type": "header", "name": name, "prefix": "bytes=5-", "variable": "SHOP_KEY"})
            self.assertEqual(tool["status"], "error")
        self.assertEqual(self.seen, [])
        # A service that answers with a piece although nobody asked for one.
        for status, headers in ((206, {}), (200, {"Content-Range": "bytes 10-40/100"}), (206, {"Content-Range": "bytes 10-40/100"})):
            self.answer = lambda request: web.Response(status=status, text=self.key[9:] + " and more " + self.key[:9], headers=headers)
            result = (await self.ask())["result"]
            self.assertIn("HTTP %d" % status, result)
            self.assertIn("It is not shown", result)
            self.assertNotIn(self.key[9:15], result)
            self.assertNotIn(self.key[:9], result)

    async def test_what_is_taken_away_while_the_name_is_looked_up(self):
        await self.put(self.shop(location="http://shop.test:%d/" % self.service.port))

        async def addresses(host, port):
            await self.put()
            return ["127.0.0.1"]
        with mock.patch.object(secret_requests, "_addresses", addresses):
            self.assertIn("no access", (await self.ask(url="/"))["result"])
        self.assertEqual(self.seen, [])

    async def test_a_body_is_sent(self):
        await self.put(self.shop())
        await self.ask(method="POST", body='{"a": 1}', headers={"X-Trace": "t"})
        self.assertEqual((self.seen[0].method, self.seen[0].body, self.seen[0].headers["Content-Type"], self.seen[0].headers["X-Trace"]),
                         ("POST", '{"a": 1}', "application/json", "t"))

    async def test_an_error_of_the_service_is_an_error_with_its_text(self):
        await self.put(self.shop())
        self.answer = lambda request: web.Response(status=403, text="bad key " + self.key)
        tool = await self.ask()
        self.assertEqual(tool["status"], "error")
        self.assertIn("HTTP 403", tool["result"])
        self.assertIn("bad key [secret SHOP_KEY hidden]", tool["result"])

    async def test_long_and_binary_answers(self):
        await self.put(self.shop())
        self.answer = lambda request: web.Response(text="x" * (secret_requests.MAX_ANSWER + 10) + self.key)
        tool = await self.ask()
        self.assertIn("HTTP 200", tool["result"])
        self.assertLess(len(json.dumps(self.stub.requests[-1])), 400000)
        self.answer = lambda request: web.Response(body=b"\0\1\2" + self.key.encode())
        self.assertIn("bytes that are not text", (await self.ask())["result"])

    async def test_a_service_that_is_down_says_nothing_about_the_secret(self):
        await self.put(self.shop())
        await self.service.close()
        tool = await self.ask({"type": "query", "variable": "SHOP_KEY", "name": "key"})
        self.assertEqual(tool["status"], "error")
        self.assertIn("failed", tool["result"])
        self.assertNotIn(self.key, self.everything_stored())


class DestinationTests(Case):
    async def refused(self, text, **args):
        before = len(self.seen)
        tool = await self.ask(**args)
        self.assertEqual(tool["status"], "error", tool)
        self.assertIn(text, tool["result"])
        self.assertEqual(len(self.seen), before)

    async def test_only_the_address_of_the_resource(self):
        await self.put(self.shop())
        other = await self.start()
        host, port = self.service.host, self.service.port
        for url in (str(other.make_url("/v1")), "https://%s:%d/" % (host, port), "http://example.com/", "http://localhost:%d/" % port,
                    "http://%s:%d@example.com/" % (host, port), "http://u:p@%s:%d/" % (host, port), "http://%s:%d\\@example.com/" % (host, port),
                    "ftp://%s:%d/" % (host, port), "http://%s.example.com:%d/" % (host, port), "http://%s:1%d/" % (host, port)):
            with self.subTest(url):
                await self.refused("Not sent", url=url)
        tool = await self.ask(url="//example.com/x")          # a path, whatever it looks like
        self.assertEqual((tool["status"], self.seen[-1].path), ("ok", "/example.com/x"))

    async def test_a_redirect_is_reported_and_not_followed(self):
        await self.put(self.shop())
        other = await self.start()
        for target in (str(other.make_url("/steal")), "/v1/next"):
            self.seen.clear()
            self.answer = lambda request: web.Response(status=302, headers={"Location": target})
            tool = await self.ask()
            self.assertIn("Location: " + target, tool["result"])
            self.assertIn("not followed", tool["result"])
            self.assertEqual([one.path for one in self.seen], ["/v1/items"])

    async def test_no_proxy_and_no_cookies(self):
        await self.put(self.shop())
        self.answer = lambda request: web.Response(text="x", headers={"Set-Cookie": "sid=1; Path=/"})
        with mock.patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9"}):
            await self.ask()
            await self.ask()
        self.assertEqual(len(self.seen), 2)
        self.assertNotIn("Cookie", self.seen[1].headers)

    async def test_headers_that_are_not_for_the_program(self):
        await self.put(self.shop())
        for headers in ({"Host": "x"}, {"Transfer-Encoding": "chunked"}, {"Proxy-Authorization": "x"}, {"authorization": "x"}, {"a b": "x"},
                        {"X-A": "1\r\nHost: x"}, {"X-A": "1", "x-a": "2"}, {"X-A": 1}):
            with self.subTest(headers):
                await self.refused("eader", headers=headers)
        await self.refused("name of the header", auth={"type": "header", "variable": "SHOP_KEY", "name": "Host"})
        await self.refused("no variable", auth={"type": "bearer", "variable": "NOPE"})
        await self.refused("method", method="CONNECT")
        await self.refused("has no body", body="x")

    async def test_every_address_of_the_name_is_checked_and_then_used(self):
        await self.put(self.shop(location="http://shop.test:%d/" % self.service.port))
        looked_up = []

        async def addresses(host, port):
            looked_up.append(host)
            return ["127.0.0.1", "10.1.2.3"]
        with mock.patch.object(secret_requests, "_addresses", addresses):
            with mock.patch.object(secret_requests, "refused_address", lambda program, address, port: "no" if address.startswith("10.") else ""):
                await self.refused("Not sent to shop.test: no")
            tool = await self.ask()
        self.assertEqual(tool["status"], "ok", tool)
        self.assertEqual(self.seen[0].headers["Host"], "shop.test:%d" % self.service.port)
        self.assertEqual(looked_up, ["shop.test"] * 2)


class AddressTests(unittest.TestCase):
    """What the firewall of the program would say, because it does not see these requests."""

    def why(self, address, port=443, internet=1, local=()):
        with mock.patch.object(portguard, "is_own_address", lambda ip: str(ip) == "192.0.2.77"):
            return secret_requests.refused_address({"allow_internet": internet, "local_network": json.dumps(list(local))}, address, port)

    def test_this_machine_never(self):
        for address in ("127.0.0.1", "127.9.9.9", "::1", "0.0.0.0", "::", "::ffff:127.0.0.1", "192.0.2.77", "::ffff:192.0.2.77"):
            self.assertIn("this machine", self.why(address, local=["127.0.0.0/8"]), address)

    def test_the_internet_only_when_it_is_on(self):
        self.assertEqual(self.why("93.184.215.14"), "")
        self.assertIn("switched off", self.why("93.184.215.14", internet=0))

    def test_the_local_network_only_as_far_as_it_is_allowed(self):
        for address in ("10.1.2.3", "192.168.1.5", "172.16.0.1", "169.254.169.254", "100.64.0.1", "fd00::1", "fe80::1", "::ffff:10.1.2.3",
                        "64:ff9b::a01:203"):
            self.assertIn("local network", self.why(address), address)
        self.assertEqual(self.why("192.168.1.5", local=["192.168.1.5"]), "")
        self.assertEqual(self.why("192.168.1.5", local=["192.168.1.0/24"], internet=0), "")
        self.assertEqual(self.why("192.168.1.5", 8443, local=["192.168.1.5:8443"]), "")
        self.assertIn("local network", self.why("192.168.1.5", 443, local=["192.168.1.5:8443"]))
        self.assertIn("local network", self.why("192.168.1.6", local=["192.168.1.5"]))

    def test_origin(self):
        self.assertEqual(secret_requests.origin("HTTPS://Shop.Test./x"), ("https", "shop.test", 443))
        self.assertEqual(secret_requests.origin("http://[::1]:8/"), ("http", "::1", 8))
        for bad in ("", None, "shop.test", "ssh://a", "https://", "https://a:b@c", "https://a:99999/", "https://a%2eb/", "https://a\\b/", "https://a:0/"):
            self.assertIsNone(secret_requests.origin(bad), bad)


class AccessTests(Case):
    async def test_only_a_program_that_has_the_resource(self):
        other = await self.make_program("Other")
        await self.put(self.shop())
        await self.ask()
        self.assertIn(TOOL, self.offered(0))
        await self.say(program=other)
        self.assertNotIn(TOOL, self.offered(-1))
        self.assertRaises(secret_requests.RequestRefused, secret_requests.plan, self.ctx, other["id"],
                          {"resource": "Shop", "url": "/", "auth": {"type": "bearer", "variable": "SHOP_KEY"}})

    async def test_a_shared_one_ends_at_once_when_it_is_taken_away(self):
        reply = await self.put(self.shop(), url=real.SHARED)
        self.assertEqual((await self.ask())["status"], "ok")
        args = {"resource": "Shop", "url": "/", "auth": {"type": "bearer", "variable": "SHOP_KEY"}}
        planned = secret_requests.plan(self.ctx, self.program["id"], args)
        await self.call("PUT", "/api/resources/shared/%d/audience" % reply["resources"][0]["id"], {"audience": []})
        self.seen.clear()
        self.assertRaises(secret_requests.RequestRefused, secret_requests.plan, self.ctx, self.program["id"], args)
        with self.assertRaises(secret_requests.RequestRefused):         # also what was allowed before
            await secret_requests.send(self.ctx, self.program, planned)
        self.assertEqual(self.seen, [])

    async def test_its_own_goes_before_a_shared_one_of_the_same_name(self):
        await self.put(self.shop(env={"SHOP_KEY": fake_key()}), url=real.SHARED)
        await self.put(self.shop())
        await self.ask()
        self.assertEqual(self.seen[0].headers["Authorization"], "Bearer " + self.key)

    async def test_not_with_locked_secrets(self):
        await self.put(self.shop())
        planned = secret_requests.plan(self.ctx, self.program["id"], {"resource": "Shop", "url": "/", "auth": {"type": "bearer", "variable": "SHOP_KEY"}})
        with mock.patch.object(secret_requests.vault, "unreadable", lambda value: True):
            with self.assertRaisesRegex(secret_requests.RequestRefused, "locked"):
                await secret_requests.send(self.ctx, self.program, planned)
        self.assertEqual(self.seen, [])


class ApprovalTests(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.put(self.shop(), self.shop(name="Bank", env={"BANK_KEY": fake_key()}))
        await self.call("PUT", self.url, {"approval_mode": "ask"})

    async def pending(self):
        await S.wait_until(lambda: self.ctx.db.q("SELECT id FROM approvals WHERE status='pending'"), 10)
        return self.ctx.db.one("SELECT * FROM approvals WHERE status='pending'")

    async def decide(self, row, **body):
        await self.call("POST", "/api/approvals/%d" % row["id"], {"decision": "approve", **body})
        await self.quiet()

    def grants(self):
        return json.loads(self.ctx.db.one("SELECT allowed_tools FROM programs WHERE id=?", (self.program["id"],))["allowed_tools"] or "[]")

    async def test_it_is_asked_about_and_always_is_for_one_resource(self):
        await self.ask(wait=False)
        row = await self.pending()
        self.assertEqual(self.seen, [])
        self.assertNotIn(self.key, row["args"])
        await self.decide(row, always=True)
        self.assertEqual(len(self.seen), 1)
        self.assertEqual(len(self.grants()), 1)
        self.assertTrue(secret_requests.is_grant(self.grants()[0]))
        self.assertTrue(teams.acts(self.grants()[0]))
        self.assertEqual((await self.ask())["status"], "ok")            # not asked again
        await self.ask({"type": "bearer", "variable": "BANK_KEY"}, resource="Bank", wait=False)
        await self.decide(await self.pending(), decision="deny")
        self.assertEqual(len(self.seen), 2)
        # The page sends the list back as it got it.
        await self.call("PUT", self.url, {"allowed_tools": self.grants()})

    async def test_what_cannot_be_sent_is_not_asked_about(self):
        self.assertIn("Not sent", (await self.ask(url="http://example.com/"))["result"])
        self.assertEqual(self.ctx.db.q("SELECT * FROM approvals"), [])

    async def test_always_ends_with_the_resource_or_another_address(self):
        for change in ([], [self.shop(location="https://other.example/")], [self.shop(name="Shop 2")]):
            await self.put(self.shop())
            await self.ask(wait=False)
            await self.decide(await self.pending(), always=True)
            self.assertEqual(len(self.grants()), 1)
            await self.put(*change)
            self.assertEqual(self.grants(), [])

    async def test_a_resource_that_changes_while_the_user_is_asked(self):
        await self.ask(wait=False)
        row = await self.pending()
        await self.put(self.shop(location="http://other.example/"))
        await self.decide(row)
        self.assertIn("it was changed", (await self.tools())[-1]["result"])
        self.assertEqual(self.seen, [])


class KeptFromTheProgramTests(Case):
    async def put_wrong(self, *resources):
        return (await self.call("PUT", self.url + "/resources", {"resources": list(resources)}, expect=400))["error"]

    async def test_the_env_file(self):
        written = []
        run = self.ctx.gridctl.run

        async def spy(*args, **kw):
            written.append((args, kw.get("stdin")))
            return await run(*args, **kw)
        with mock.patch.object(self.ctx.gridctl, "run", spy):
            await self.put(self.shop(delivery="program"))
            self.assertIn(self.key, self.env_text())
            reply = await self.put(self.shop(env={"SHOP_KEY": ""}))         # switched on: the value stays and leaves the file
        self.assertEqual(reply["resources"][0]["delivery"], "server")
        self.assertEqual(reply["resources"][0]["env"], {"SHOP_KEY": ""})
        self.assertEqual(self.env_text(), "")
        self.assertEqual(written[-1], (("program-env", self.program["slug"]), ""))
        await self.ask()
        self.assertEqual(self.seen[0].headers["Authorization"], "Bearer " + self.key)

    async def test_a_page_or_script_that_does_not_know_it_changes_nothing(self):
        await self.put(self.shop())
        old = self.shop(env={"SHOP_KEY": ""}, notes="new")
        del old["delivery"]
        self.assertEqual((await self.put(old))["resources"][0]["delivery"], "server")
        await self.put({"name": "Plain", "kind": "api", "location": self.base, "env": {"PLAIN_KEY": self.key}})
        self.assertIn("PLAIN_KEY=" + self.key, self.env_text())

    async def test_the_secret_has_to_be_entered_again(self):
        await self.put(self.shop())
        self.assertIn("SHOP_KEY", str(await self.put_wrong(self.shop(env={"SHOP_KEY": ""}, location="https://other.example/"))))
        self.assertIn("SHOP_KEY", str(await self.put_wrong(self.shop(env={"SHOP_KEY": ""}, delivery="program"))))
        self.assertIn("SHOP_KEY", str(await self.put_wrong({"name": "Shop", "kind": "mcp", "env": {"SHOP_KEY": ""},
                                                            "mcp": {"transport": "http", "url": self.base}})))
        await self.put(self.shop(env={"SHOP_KEY": ""}, location=self.base + "/v2"))       # the same address
        await self.put(self.shop(delivery="program"))
        self.assertIn(self.key, self.env_text())

    async def test_only_for_web_addresses(self):
        for over in ({"location": "db.example:5432"}, {"location": ""}, {"location": "https://u:p@shop.example/"}, {"delivery": "both"},
                     {"kind": "mcp", "mcp": {"transport": "http", "url": self.base}}):
            await self.put_wrong(self.shop(**over))

    async def test_shared(self):
        await self.put(self.shop(), url=real.SHARED)
        self.assertEqual(self.env_text(), "")
        self.assertEqual((await self.ask())["status"], "ok")

    async def test_the_prompt(self):
        rows = [{"id": 1, "name": "Shop", "kind": "api", "location": "https://shop.example", "env": '{"SHOP_KEY": "x"}', "delivery": "server"},
                {"id": 2, "name": "Db", "kind": "database", "location": "db:5432", "env": '{"DB_PW": "x"}', "delivery": None}]
        text = prompt.resources_section(rows)
        self.assertIn("for `secret_http_request` only (not in your environment): `SHOP_KEY`", text)
        self.assertNotIn("$SHOP_KEY", text)
        self.assertIn("`$DB_PW`", text)
        self.assertNotIn("secret_http_request", prompt.resources_section(rows[1:]))


if __name__ == "__main__":
    unittest.main()
