"""MCP resources and shared resources over the HTTP API (fake gridctl/programd, fake Runtime):
configuration and validation, write-only secrets, the test routes, shared scoping (env merge,
new programs), limits, middleware and the migration of an older database."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_foundation_support import H, Harness  # noqa: E402

import mock_mcp  # noqa: E402

from cybertron import mcp  # noqa: E402
from cybertron.db import Database  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
MOCK = str(ROOT / "scripts" / "mock_mcp.py")
SECRET = "Bearer tok-SECRET-0123456789"
SHARED = "/api/resources/shared"


def http_res(url, name="Mock", **over):
    cfg = {"transport": "http", "url": url}
    cfg.update(over)
    return {"name": name, "kind": "mcp", "mcp": cfg}


def stdio_res(name="Local", *flags, **over):
    cfg = {"transport": "stdio", "command": sys.executable, "args": [MOCK, "--stdio", *flags]}
    cfg.update(over)
    return {"name": name, "kind": "mcp", "mcp": cfg}


class Case(unittest.IsolatedAsyncioTestCase):
    server_kw: dict = {}
    mock_kw: dict = {}

    async def asyncSetUp(self):
        self.h = await Harness.start()
        self.addAsyncCleanup(self.h.close)
        self.call = self.h.call
        self.ctx = self.h.ctx
        self.ctx.programd.backend.mcp_local = True
        self.mock = mock_mcp.MockMcp(**self.mock_kw)
        self.srv = mock_mcp.MockHttpServer(self.mock, **self.server_kw).start()
        self.addCleanup(self.srv.stop)
        self.events: list[tuple] = []
        publish = self.ctx.events.publish

        def record(kind, data=None):
            self.events.append((kind, json.loads(json.dumps(data))))
            publish(kind, data)
        self.ctx.events.publish = record
        self.program = await self.h.make_program()
        self.url = "/api/programs/%d/resources" % self.program["id"]

    async def put(self, *resources, url=None, expect=200):
        return await self.call("PUT", url or self.url, {"resources": list(resources)}, expect=expect)

    def stored(self, rid):
        return json.loads(self.ctx.db.one("SELECT mcp FROM resources WHERE id=?", (rid,))["mcp"])

    async def everything(self):
        """Every place a secret could leak to a client."""
        parts = [await self.call("GET", self.url), await self.call("GET", SHARED), await self.call("GET", "/api/audit"),
                 await self.call("GET", "/api/state"), self.events]
        return json.dumps(parts)


class ConfigTests(Case):
    server_kw = {"require_header": ("Authorization", SECRET)}

    async def test_http_server_shape_and_write_only_headers(self):
        out = await self.put(http_res(self.srv.url, headers={"Authorization": SECRET, "X-Team": "blue-team-7"},
                                      timeout_seconds=30), {"name": "Wiki", "kind": "url", "location": "https://w"})
        res, wiki = out["resources"]
        self.assertEqual(out["shared"], [])
        self.assertNotIn("mcp", wiki)
        self.assertEqual((wiki["scope"], res["scope"], res["kind"]), ("program", "program", "mcp"))
        self.assertEqual(res["mcp"], {
            "transport": "http", "enabled": True, "timeout_seconds": 30, "disabled_tools": [],
            "url": self.srv.url, "headers": {"Authorization": "", "X-Team": ""},
            "header_keys": ["Authorization", "X-Team"], "verify_tls": True,
            "status": "untested", "last_error": "", "fetched_at": None, "server": None, "tools": [],
            "tool_count": 0, "changed_tools": [], "dropped_tools": 0, "slug": "mock"})
        self.assertEqual(self.stored(res["id"])["headers"], {"Authorization": SECRET, "X-Team": "blue-team-7"})

        # test it: connects with the stored headers, lists tools, caches them
        test = await self.call("POST", "%s/%d/mcp/test" % (self.url, res["id"]))
        self.assertEqual(set(test), {"ok", "server", "tools", "error", "resource"})
        self.assertEqual((test["ok"], test["error"]), (True, None))
        self.assertEqual(test["server"], {"name": "mock-mcp", "version": "1.0.0", "protocol": "2025-11-25"})
        self.assertEqual([t["name"] for t in test["tools"]], ["echo", "add", "fail", "slow", "big"])
        self.assertEqual(test["tools"][0], {"name": "echo", "description": test["tools"][0]["description"],
                                            "enabled": True, "exposed_as": "mcp__mock__echo"})
        self.assertTrue(test["tools"][0]["description"])
        self.assertEqual(self.srv.seen_headers[0]["authorization"], SECRET)
        got = (await self.call("GET", self.url))["resources"][0]["mcp"]
        self.assertEqual((got["status"], got["tool_count"], got["server"]["name"]), ("ok", 5, "mock-mcp"))
        self.assertTrue(got["fetched_at"])
        self.assertEqual(got, test["resource"]["mcp"])

        # switching tools off goes through the same update; "" keeps the stored header values and
        # the cached tool list stays (the connection did not change)
        out = await self.put(dict(http_res(self.srv.url, headers={"Authorization": "", "X-Team": ""}, timeout_seconds=30,
                                           disabled_tools=["fail", "big"]), id=res["id"]), wiki)
        again = out["resources"][0]
        self.assertEqual(again["id"], res["id"])
        self.assertEqual(self.stored(res["id"])["headers"], {"Authorization": SECRET, "X-Team": "blue-team-7"})
        self.assertEqual([(t["name"], t["enabled"]) for t in again["mcp"]["tools"]],
                         [("echo", True), ("add", True), ("fail", False), ("slow", True), ("big", False)])
        self.assertEqual(again["mcp"]["disabled_tools"], ["fail", "big"])
        self.assertEqual(again["mcp"]["status"], "ok")
        # a header is matched whatever its case; one that is left out is removed
        out = await self.put(dict(http_res(self.srv.url, headers={"authorization": ""}), id=res["id"]), wiki)
        self.assertEqual(self.stored(res["id"])["headers"], {"authorization": SECRET})
        self.assertEqual(out["resources"][0]["mcp"]["header_keys"], ["authorization"])

        # nothing secret in any reply, event or audit entry
        dump = await self.everything()
        for secret in (SECRET, "tok-SECRET", "blue-team-7"):
            self.assertNotIn(secret, dump)
        self.assertNotIn(SECRET, json.dumps([out, test]))
        audit = [e for e in (await self.call("GET", "/api/audit"))["entries"] if e["action"] == "resources.update"]
        entry = json.loads(audit[0]["detail"])["resources"][0]["mcp"]
        self.assertEqual(entry["header_keys"], ["authorization"])
        self.assertTrue(entry["origin"].startswith("http://127.0.0.1:"))
        self.assertIn(("resources.updated", {"program_id": self.program["id"]}), self.events)

    async def test_changing_the_connection_clears_the_cache_and_needs_the_secret_again(self):
        res = (await self.put(http_res(self.srv.url, headers={"Authorization": SECRET})))["resources"][0]
        await self.call("POST", "%s/%d/mcp/test" % (self.url, res["id"]))
        # same origin, other path: stored header may be kept, cache is dropped
        out = await self.put(dict(http_res(self.srv.url + "?v=2", headers={"Authorization": ""}), id=res["id"]))
        self.assertEqual(out["resources"][0]["mcp"]["status"], "untested")
        self.assertEqual(self.stored(res["id"])["headers"], {"Authorization": SECRET})
        # another origin: the stored value is never sent there
        elsewhere = dict(http_res("https://elsewhere.example/mcp", headers={"Authorization": ""}), id=res["id"])
        err = await self.put(elsewhere, expect=400)
        self.assertIn("Enter the value of header Authorization again", err["error"])
        self.assertEqual(self.stored(res["id"])["url"], self.srv.url + "?v=2")
        elsewhere["mcp"]["headers"] = {"Authorization": "Bearer other-value-123"}
        await self.put(elsewhere)
        self.assertEqual(self.stored(res["id"])["headers"], {"Authorization": "Bearer other-value-123"})

    async def test_wrong_secret_is_a_failed_test_not_a_leak(self):
        res = (await self.put(http_res(self.srv.url, headers={"Authorization": "Bearer wrong-secret-value"})))["resources"][0]
        test = await self.call("POST", "%s/%d/mcp/test" % (self.url, res["id"]))
        self.assertEqual((test["ok"], test["server"], test["tools"]), (False, None, []))
        self.assertIn("HTTP 401", test["error"])
        self.assertEqual(test["resource"]["mcp"]["status"], "error")
        self.assertEqual(test["resource"]["mcp"]["last_error"], test["error"])
        self.assertNotIn("wrong-secret-value", json.dumps(test) + await self.everything())

    async def test_validation(self):
        ok = self.srv.url
        bad = [
            {"name": "x", "kind": "mcp"},
            {"name": "x", "kind": "mcp", "mcp": "http"},
            http_res(ok, transport="websocket"),
            http_res(""), http_res("ftp://host/x"), http_res("file:///etc/passwd"), http_res("http://"),
            http_res("https://user:pw@host/mcp"), http_res("https://host/mcp#frag"), http_res("https://ho st/"),
            http_res("https://host:99999/"),
            http_res(ok, headers=["A: b"]), http_res(ok, headers={"Bad Name": "v"}), http_res(ok, headers={"A": "x\r\nB: y"}),
            http_res(ok, headers={"New": ""}), http_res(ok, headers={"Host": "evil"}),
            http_res(ok, headers={"Mcp-Session-Id": "x"}), http_res(ok, headers={"A": "1", "a": "2"}),
            http_res(ok, headers={"A": 5}),
            http_res(ok, timeout_seconds=4), http_res(ok, timeout_seconds=601), http_res(ok, timeout_seconds="soon"),
            http_res(ok, enabled="yes"), http_res(ok, verify_tls="no"),
            http_res(ok, disabled_tools="echo"), http_res(ok, disabled_tools=[1]),
            stdio_res(command=""), stdio_res(command="a\nb"), stdio_res(args="--flag"), stdio_res(args=[1]),
            stdio_res(args=["x"] * 65), stdio_res(env={"PATH": "/evil"}), stdio_res(env={"LD_PRELOAD": "/x.so"}),
            stdio_res(env={"lower": "v"}), stdio_res(env={"A": "1\nB=2"}), stdio_res(env={"CYBERTRON_X": "1"}),
            stdio_res(cwd="/etc"), stdio_res(cwd="../../etc"), stdio_res(cwd="a/../../b"),
        ]
        for res in bad:
            err = await self.put(res, expect=400)
            self.assertTrue(err["error"], res)
        self.assertEqual((await self.call("GET", self.url))["resources"], [])
        self.assertIn("mcp.url must start with http:// or https://", (await self.put(http_res("ftp://h/x"), expect=400))["error"])
        # defaults
        res = (await self.put(http_res(ok)))["resources"][0]["mcp"]
        self.assertEqual((res["timeout_seconds"], res["enabled"], res["verify_tls"]), (60, True, True))

    async def test_test_route_errors(self):
        out = await self.put(http_res(self.srv.url, headers={"Authorization": SECRET}), {"name": "Note", "kind": "note"})
        res, note = out["resources"]
        base = self.url + "/%d/mcp/test"
        await self.call("POST", base % note["id"], expect=400)
        await self.call("POST", base % 99999, expect=404)
        other = await self.h.make_program("Other")
        await self.call("POST", "/api/programs/%d/resources/%d/mcp/test" % (other["id"], res["id"]), expect=404)
        await self.call("POST", "/api/programs/999/resources/%d/mcp/test" % res["id"], expect=404)
        await self.call("POST", "%s/%d/mcp/test" % (SHARED, res["id"]), expect=404)       # not a shared one
        await self.call("POST", "/api/kill", {"on": True})
        err = await self.call("POST", base % res["id"], expect=409)
        self.assertIn("kill switch", err["error"])
        await self.call("POST", "/api/kill", {"on": False})
        self.assertTrue((await self.call("POST", base % res["id"]))["ok"])


class StdioApiTests(Case):
    async def test_stdio_shape_test_and_cleanup(self):
        out = await self.put(stdio_res("Local Tools", "--page-size", "2", env={"MCP_TOKEN": "stdio-secret-9876"},
                                       cwd="~/work"))
        res = out["resources"][0]
        self.assertEqual({k: res["mcp"][k] for k in ("transport", "command", "args", "env", "env_keys", "cwd")}, {
            "transport": "stdio", "command": sys.executable, "args": [MOCK, "--stdio", "--page-size", "2"],
            "env": {"MCP_TOKEN": ""}, "env_keys": ["MCP_TOKEN"], "cwd": "~/work"})
        self.assertNotIn("url", res["mcp"])
        self.assertEqual(res["mcp"]["slug"], "local_tools")
        # the server's own variables are not the program's shell environment
        self.assertEqual(self.ctx.gridctl.backend.programs["scout"]["env"], "")
        self.assertEqual((res["env"], res["env_keys"]), ({}, []))

        # cwd must exist inside the home: the failure is a failed test with a message
        test = await self.call("POST", "%s/%d/mcp/test" % (self.url, res["id"]))
        self.assertFalse(test["ok"])
        self.assertIn("work", test["error"])

        out = await self.put(dict(stdio_res("Local Tools", "--page-size", "2", env={"MCP_TOKEN": ""}), id=res["id"]))
        self.assertEqual(self.stored(res["id"])["env"], {"MCP_TOKEN": "stdio-secret-9876"})
        test = await self.call("POST", "%s/%d/mcp/test" % (self.url, res["id"]))
        self.assertTrue(test["ok"], test)
        self.assertEqual(len(test["tools"]), 5)
        self.assertEqual(test["tools"][1]["exposed_as"], "mcp__local_tools__add")
        sup = self.ctx.programd.backend._mcp["scout"]
        (server,) = sup.status()["servers"]
        self.assertEqual((server["id"], server["alive"]), ("r%d" % res["id"], True))
        self.assertNotIn("stdio-secret-9876", await self.everything())

        # removing the resource stops its process
        await self.put()
        for _ in range(200):
            if not sup.status()["servers"]:
                break
            import asyncio
            await asyncio.sleep(0.02)
        self.assertEqual(sup.status()["servers"], [])

    async def test_program_delete_and_desktop_stop_end_the_servers(self):
        res = (await self.put(stdio_res()))["resources"][0]
        path = "%s/%d/mcp/test" % (self.url, res["id"])
        self.assertTrue((await self.call("POST", path))["ok"])
        sup = self.ctx.programd.backend._mcp["scout"]
        self.assertEqual(len(sup.status()["servers"]), 1)
        await self.call("POST", "/api/programs/%d/desktop" % self.program["id"], {"action": "stop"})
        self.assertEqual(sup.status()["servers"], [])
        await self.call("POST", "/api/programs/%d/desktop" % self.program["id"], {"action": "start"})
        self.assertTrue((await self.call("POST", path))["ok"])
        self.assertEqual(len(sup.status()["servers"]), 1)
        await self.call("DELETE", "/api/programs/%d" % self.program["id"])
        self.assertEqual(sup.status()["servers"], [])
        self.assertEqual(self.ctx.db.q("SELECT id FROM resources"), [])

    async def test_at_most_eight_stdio_servers_per_program_shared_included(self):
        many = [stdio_res("S%d" % i) for i in range(8)]
        await self.put(*many)
        err = await self.put(*many, stdio_res("S8"), expect=400)
        self.assertIn("at most 8", err["error"])
        # a switched-off one and HTTP servers do not count
        await self.put(*many, stdio_res("S8", enabled=False), http_res(self.srv.url))
        err = await self.put(stdio_res("Shared one"), url=SHARED, expect=400)
        self.assertIn("Scout would exceed", err["error"])
        await self.put(*many[:7])
        await self.put(stdio_res("Shared one"), url=SHARED)
        await self.put(*many, expect=400)

    async def test_shared_stdio_server_needs_a_program_to_test(self):
        res = (await self.put(stdio_res("Shared Local"), url=SHARED))["resources"][0]
        base = "%s/%d/mcp/test" % (SHARED, res["id"])
        self.assertIn("?program=", (await self.call("POST", base, expect=400))["error"])
        await self.call("POST", base + "?program=abc", expect=400)
        await self.call("POST", base + "?program=9999", expect=404)
        test = await self.call("POST", base + "?program=%d" % self.program["id"])
        self.assertTrue(test["ok"], test)
        self.assertEqual(test["resource"]["scope"], "shared")
        # and through the program's own route
        self.assertTrue((await self.call("POST", "%s/%d/mcp/test" % (self.url, res["id"])))["ok"])

    async def test_simulation_mode_without_opt_in(self):
        self.ctx.programd.backend.mcp_local = False
        res = (await self.put(stdio_res()))["resources"][0]
        test = await self.call("POST", "%s/%d/mcp/test" % (self.url, res["id"]))
        self.assertFalse(test["ok"])
        self.assertIn("simulation mode", test["error"])


class SharedTests(Case):
    async def test_routes_shape_and_scope(self):
        self.assertEqual(await self.call("GET", SHARED), {"resources": []})
        out = await self.put({"name": "Company wiki", "kind": "url", "location": "https://wiki.corp", "notes": "read me",
                              "env": {"WIKI_TOKEN": "shared-secret-1"}}, http_res(self.srv.url, "Shared MCP"), url=SHARED)
        self.assertEqual(set(out), {"resources"})
        wiki, shared_mcp = out["resources"]
        self.assertEqual((wiki["scope"], wiki["env"], wiki["env_keys"]), ("shared", {"WIKI_TOKEN": ""}, ["WIKI_TOKEN"]))
        self.assertEqual(shared_mcp["mcp"]["slug"], "shared_mcp")
        self.assertIn(("resources.updated", {"program_id": None}), self.events)

        mine = await self.call("GET", self.url)
        self.assertEqual(mine["resources"], [])
        self.assertEqual([r["id"] for r in mine["shared"]], [wiki["id"], shared_mcp["id"]])
        # a program's PUT replaces only its own list
        await self.put({"name": "Own", "kind": "note"})
        self.assertEqual(len((await self.call("GET", SHARED))["resources"]), 2)
        self.assertEqual(len((await self.call("GET", self.url))["shared"]), 2)
        # a shared MCP server can be tested without a program (HTTP) and through a program
        test = await self.call("POST", "%s/%d/mcp/test" % (SHARED, shared_mcp["id"]))
        self.assertTrue(test["ok"])
        test = await self.call("POST", "%s/%d/mcp/test" % (self.url, shared_mcp["id"]))
        self.assertEqual(test["tools"][0]["exposed_as"], "mcp__shared_mcp__echo")
        self.assertNotIn("shared-secret-1", await self.everything())
        audit = [e["action"] for e in (await self.call("GET", "/api/audit"))["entries"]]
        self.assertIn("resources.shared_update", audit)
        # ids of shared and per-program resources never collide, and the shared list survives program deletion
        await self.call("DELETE", "/api/programs/%d" % self.program["id"])
        self.assertEqual(len((await self.call("GET", SHARED))["resources"]), 2)

    async def test_env_is_delivered_to_every_program_and_the_programs_own_value_wins(self):
        fake = self.ctx.gridctl.backend
        other = await self.h.make_program("Other")
        await self.put({"name": "Own", "kind": "api", "env": {"TOKEN": "program-value", "ONLY_PROGRAM": "1"}})
        self.assertEqual(fake.programs["scout"]["env"], "TOKEN=program-value\nONLY_PROGRAM=1\n")
        await self.put({"name": "S", "kind": "api", "env": {"TOKEN": "shared-value", "ONLY_SHARED": "2"}}, url=SHARED)
        self.assertEqual(fake.programs["other"]["env"], "TOKEN=shared-value\nONLY_SHARED=2\n")
        self.assertEqual(fake.programs["scout"]["env"], "TOKEN=program-value\nONLY_SHARED=2\nONLY_PROGRAM=1\n")
        # a program created later starts with the shared variables
        await self.h.make_program("Newcomer")
        self.assertEqual(fake.programs["newcomer"]["env"], "TOKEN=shared-value\nONLY_SHARED=2\n")
        # the program's own update keeps the shared part
        await self.put({"name": "Own", "kind": "api", "env": {"ONLY_PROGRAM": "9"}})
        self.assertEqual(fake.programs["scout"]["env"], "TOKEN=shared-value\nONLY_SHARED=2\nONLY_PROGRAM=9\n")
        # unchanged env: nothing is pushed
        n = len([c for c in fake.calls if c[0] == "program-env"])
        shared = (await self.call("GET", SHARED))["resources"][0]
        await self.put({"id": shared["id"], "name": "S renamed", "kind": "api", "env": {"TOKEN": "", "ONLY_SHARED": ""}},
                       url=SHARED)
        self.assertEqual(len([c for c in fake.calls if c[0] == "program-env"]), n)
        # removing the shared resource removes its variables everywhere
        await self.put(url=SHARED)
        self.assertEqual(fake.programs["other"]["env"], "")
        self.assertEqual(fake.programs["scout"]["env"], "ONLY_PROGRAM=9\n")
        self.assertEqual(other["slug"], "other")

    async def test_failed_delivery_is_reported_and_retried(self):
        fake = self.ctx.gridctl.backend
        fake.fail["program-env"] = "disk full"
        out = await self.put({"name": "S", "kind": "api", "env": {"A": "1"}}, url=SHARED)
        self.assertEqual(len(out["resources"]), 1)                   # saved all the same
        self.assertEqual(len(out["warnings"]), 1)
        self.assertIn("Scout", out["warnings"][0])
        self.assertEqual(fake.programs["scout"]["env"], "")
        del fake.fail["program-env"]
        # the next change (even one that does not touch the variables) delivers them
        out = await self.put({"name": "Note", "kind": "note"})
        self.assertEqual(fake.programs["scout"]["env"], "A=1\n")
        self.assertNotIn("warnings", await self.put({"name": "S", "kind": "api", "env": {"A": ""}}, url=SHARED))

    async def test_shared_validation(self):
        await self.put({"name": "x", "kind": "weird"}, url=SHARED, expect=400)
        await self.put({"name": "x", "env": {"PATH": "/evil"}}, url=SHARED, expect=400)
        await self.call("PUT", SHARED, {"resources": "nope"}, expect=400)
        await self.put(http_res("ftp://x"), url=SHARED, expect=400)
        self.assertEqual(await self.call("GET", SHARED), {"resources": []})


class MiddlewareTests(Case):
    async def test_csrf_header_host_and_login_are_required(self):
        res = (await self.put(http_res(self.srv.url)))["resources"][0]
        shared = (await self.put(http_res(self.srv.url, "S"), url=SHARED))["resources"][0]
        writes = [("PUT", SHARED, {"resources": []}), ("PUT", self.url, {"resources": []}),
                  ("POST", "%s/%d/mcp/test" % (self.url, res["id"]), None),
                  ("POST", "%s/%d/mcp/test" % (SHARED, shared["id"]), None)]
        port = self.h.client.server.port
        for method, path, body in writes:
            # no X-Cybertron header (a cross-site form or fetch cannot set it)
            await self.call(method, path, body, headers={}, expect=403)
            # a foreign Origin
            await self.call(method, path, body, headers={**H, "Origin": "http://evil.example"}, expect=403)
            # DNS rebinding: a Host that is not ours
            resp = await self.h.client.request(method, path, json=body, headers={
                **H, "Host": "evil.example:%d" % port, "Origin": "http://evil.example:%d" % port})
            self.assertIn(resp.status, (400, 403, 421), path)
        resp = await self.h.client.get(SHARED, headers={"Host": "evil.example:%d" % port})
        self.assertIn(resp.status, (400, 403, 421))
        self.assertEqual(len((await self.call("GET", SHARED))["resources"]), 1)     # nothing was changed
        self.assertEqual(self.mock.log, [])                                          # and nothing was contacted
        # without a session
        self.h.client.session.cookie_jar.clear()
        for method, path, body in [("GET", SHARED, None), *writes]:
            await self.call(method, path, body, expect=401)


class MigrationTests(unittest.TestCase):
    def test_old_database_gains_the_mcp_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cybertron.db")
            conn = sqlite3.connect(path)
            conn.executescript(
                "CREATE TABLE resources(id INTEGER PRIMARY KEY, program_id INTEGER, name TEXT, kind TEXT, location TEXT,"
                " notes TEXT, env TEXT);"
                "INSERT INTO resources(program_id, name, kind, location, notes, env) "
                "VALUES(3, 'NAS', 'smb', 'smb://nas', 'n', '{\"A\": \"1\"}');")
            conn.commit()
            conn.close()
            db = Database(path)
            columns = [r["name"] for r in db.q("PRAGMA table_info(resources)")]
            self.assertEqual(columns[-3:], ["mcp", "mcp_state", "delivery"])
            row = db.one("SELECT * FROM resources")
            self.assertEqual((row["name"], row["kind"], row["env"], row["mcp"], row["mcp_state"]),
                             ("NAS", "smb", '{"A": "1"}', None, None))
            self.assertEqual(mcp.load_config(row)["transport"], "http")     # defaults, nothing stored
            db.x("INSERT INTO resources(program_id, name, kind, mcp) VALUES(0, 'S', 'mcp', ?)", ('{"transport": "http"}',))
            db.close() if hasattr(db, "close") else None
            again = Database(path)                           # idempotent
            self.assertEqual(len(again.q("SELECT id FROM resources")), 2)
            fresh = Database(os.path.join(tmp, "fresh.db"))
            self.assertEqual([r["name"] for r in fresh.q("PRAGMA table_info(resources)")], columns)


if __name__ == "__main__":
    unittest.main()
