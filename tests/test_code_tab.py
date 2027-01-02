"""The Code tab on the server: sessions, the model gateway, the context check, approval cards, stopping, and old databases.

The model is scripts/mock_llm.py over HTTP and the program is simulated, so everything between the two is real."""

import asyncio
import json
import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from cybertron import code_agent, code_rules, code_store
from cybertron.app import create_app
from cybertron.db import Database
from test_foundation_support import H

KEY = "-".join(("made", "up", "key", "for", "tests"))


def tool(name, **args):
    return "!tool %s %s\n" % (name, json.dumps(args))


class Grid:
    """The whole app with its real runtime, on a simulated grid."""

    def __init__(self, data):
        self.data = data

    async def start(self, prepare=None):
        self.app = create_app(data_dir=self.data, fake=True, auth_mode="none")
        if prepare:
            prepare(self)
        self.ctx = self.app["ctx"]
        self.ctx.code.backoff = 0.01
        code_agent.RESULT_WAIT_S = 0.2
        self.events = []
        publish = self.ctx.events.publish
        self.ctx.events.publish = lambda kind, data: (self.events.append((kind, json.loads(json.dumps(data)))), publish(kind, data))[1]
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()
        return self

    async def close(self):
        await self.client.close()

    async def call(self, method, path, body=None, expect=200):
        resp = await self.client.request(method, path, json=body, headers=H)
        text = await resp.text()
        assert resp.status == expect, "%s %s -> %s: %s" % (method, path, resp.status, text[:500])
        return json.loads(text)

    async def set_up(self, llm, protocol="openai", context=128000, **program):
        base = str(llm) if protocol == "openai" else llm.root
        self.provider = (await self.call("POST", "/api/providers", {
            "name": "Mock", "base_url": base, "model": llm.model, "api_key": KEY, "protocol": protocol, "context_tokens": context}, 201))["provider"]
        self.program = (await self.call("POST", "/api/programs", {"name": "Coder", "role": "x", **program}, 201))["program"]
        self.url = "/api/programs/%d/code" % self.program["id"]
        await self.call("PUT", self.url + "/settings", {"heavy_coding": True})
        return self

    async def session(self, **body):
        self.sid = (await self.call("POST", self.url + "/sessions", body, 201))["session"]["id"]
        self.one = "%s/sessions/%d" % (self.url, self.sid)
        return self.sid

    async def say(self, text, until=("idle", "error")):
        await self.call("POST", self.one + "/messages", {"text": text}, 202)
        return await self.until(*until)

    async def until(self, *states):
        for _ in range(500):
            got = await self.call("GET", self.one)
            if got["session"]["status"] in states:
                return got
            await asyncio.sleep(0.02)
        raise AssertionError("still %s" % got["session"])

    async def card(self):
        await self.until("waiting_approval")
        cards = (await self.call("GET", "/api/approvals"))["approvals"]
        assert len(cards) == 1
        return cards[0]

    async def next_card(self, old):
        """The one that comes after the answer to another one."""
        for _ in range(500):
            cards = [c for c in (await self.call("GET", "/api/approvals"))["approvals"] if c["id"] > old["id"]]
            if cards:
                return cards[0]
            await asyncio.sleep(0.02)
        raise AssertionError("no new card")

    async def answer(self, card, decision="approve", always=False, expect=200):
        return await self.call("POST", "/api/approvals/%d" % card["id"], {"decision": decision, "always": always}, expect)

    @property
    def backend(self):
        return self.ctx.programd.backend

    def ran(self, op):
        return [args for _, name, args in self.backend.calls if name == "code." + op]


def tools_of(got):
    return [m["tool"] for m in got["messages"] if m["kind"] == "tool"]


def run(data_dir, scenario, prepare=None):
    async def main():
        grid = await Grid(data_dir).start(prepare)
        try:
            await scenario(grid)
        finally:
            await grid.close()
    asyncio.run(asyncio.wait_for(main(), 90))


# -- the gateway -------------------------------------------------------------------------------------
@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_work_goes_through_the_users_provider(data_dir, mock_llm, protocol):
    async def scenario(g):
        await g.set_up(mock_llm, protocol)
        await g.session()
        got = await g.say("Fix it\n!think hm\n" + tool("write_file", path="a.py", content="x = 1\n") + tool("edit_file", path="a.py", old="1", new="2")
                          + tool("run_command", command="echo fine") + "!say all done")
        assert got["session"]["status"] == "idle", got["messages"][-1]
        assert [(t["name"], t["status"]) for t in tools_of(got)] == [("write_file", "ok"), ("edit_file", "ok"), ("run_command", "ok")]
        assert got["messages"][-1]["content"] == "all done" and got["messages"][-1]["reasoning"]
        assert got["session"]["title"].startswith("Fix it") and got["session"]["prompt_tokens"] > 0
        assert got["changes"] == [{"path": "code/a.py", "status": "added", "updated_at": got["changes"][0]["updated_at"]}]
        diff = await g.call("GET", g.one + "/diff?path=code/a.py")
        assert diff["hunks"][0]["lines"][0] == ["+", "x = 2"] and diff["status"] == "added"
        # Every model call came from this server, with the user's key and the model of the session.
        assert len(mock_llm.records) == 4
        for record in mock_llm.records:
            assert KEY in (record.get("x_api_key") or record["authorization"])
            assert record["body"]["model"] == mock_llm.model
            assert record["path"].endswith("/messages" if protocol == "anthropic" else "/chat/completions")
        # The program, the browser and the log never saw it.
        for where in (g.backend.calls, g.events, got, await g.call("GET", g.url), await g.call("GET", "/api/audit"), mock_llm.requests):
            assert KEY not in json.dumps(where, default=str)
        assert all(a["network"] is False for a in g.ran("exec"))
    run(data_dir, scenario)


def test_the_agent_has_no_way_to_choose_an_endpoint(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        await g.say("hello")
        offered = {t["function"]["name"] for t in mock_llm.requests[0]["tools"]}
        assert offered == {"read_file", "list_files", "find_files", "search", "edit_file", "write_file", "run_command", "todo", "explore"}
        await g.call("POST", g.url + "/sessions", {"provider_id": 999}, 404)
        got = await g.say(tool("set_provider", url="http://x") + "!say ok")
        assert tools_of(got)[-1]["status"] == "error" and "Unknown tool" in tools_of(got)[-1]["result"]
    run(data_dir, scenario)


def test_model_errors_are_shown_and_the_session_goes_on(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        got = await g.say("!error 401\n!say no")
        assert got["session"]["status"] == "error" and got["messages"][-1]["kind"] == "error"
        assert (await g.say("!error 503 1\n!say back"))["messages"][-1]["content"] == "back"
        got = await g.say("!toolraw read_file {broken\n!say then")
        assert tools_of(got)[-1]["status"] == "error" and got["messages"][-1]["content"] == "then"
        got = await g.say("".join("!toolraw read_file {broken%d\n" % n for n in range(9)) + "!say never")
        assert got["session"]["status"] == "error"
    run(data_dir, scenario)


# -- the context check --------------------------------------------------------------------------------
def test_a_model_below_the_minimum_is_refused(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm, context=32000)
        big = (await g.call("POST", "/api/providers", {"name": "Big", "base_url": str(mock_llm), "model": "big-1", "context_tokens": 64001}, 201))["provider"]
        seen = await g.call("GET", g.url)
        assert seen["min_context_tokens"] == 64000
        assert {m["model"]: m["fits"] for m in seen["models"]} == {mock_llm.model: False, "big-1": True}
        assert seen["default"]["fits"] is False
        for accept in (False, True):            # there is no way around it
            got = await g.call("POST", g.url + "/sessions", {"accept_unknown_context": accept}, 409)
            assert got["code"] == "context_too_small" and "32,000" in got["error"] and "64,000" in got["error"]
        await g.session(provider_id=big["id"])
        got = await g.call("PUT", g.one, {"provider_id": g.provider["id"], "accept_unknown_context": True}, 409)
        assert got["code"] == "context_too_small"
        assert (await g.call("GET", g.one))["session"]["model"] == "big-1"
        # The setting changes afterwards: noticed with the next message, before the model is called.
        await g.call("PUT", "/api/providers/%d" % big["id"], {"context_tokens": 16000})
        assert (await g.call("POST", g.one + "/messages", {"text": "hi"}, 409))["code"] == "context_too_small"
        assert mock_llm.requests == []
    run(data_dir, scenario)


def test_an_unknown_context_is_the_users_decision(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm, model="other-model")
        assert (await g.call("GET", g.url))["default"]["fits"] is None      # the number is about the provider's own model
        assert (await g.call("POST", g.url + "/sessions", {}, 409))["code"] == "context_unknown"
        await g.session(accept_unknown_context=True)
        await g.say("hello")
        assert mock_llm.requests[-1]["model"] == "other-model"
        g.ctx.db.x("UPDATE providers SET context_tokens=NULL")
        assert (await g.call("PUT", g.one, {"provider_id": g.provider["id"]}, 409))["code"] == "context_unknown"
        await g.call("PUT", g.one, {"provider_id": g.provider["id"], "accept_unknown_context": True})
        await g.say("hello")
        assert mock_llm.requests[-1]["model"] == mock_llm.model
    run(data_dir, scenario)


def test_the_standard_value_of_a_provider_counts_as_unknown(data_dir, mock_llm):
    """64,000 is filled in when nobody enters a number, so it says nothing about the model."""
    async def scenario(g):
        await g.set_up(mock_llm)
        other = (await g.call("POST", "/api/providers", {"name": "New", "base_url": str(mock_llm), "model": "new-1"}, 201))["provider"]
        assert other["context_tokens"] == code_agent.STANDARD_CONTEXT
        option = next(m for m in (await g.call("GET", g.url))["models"] if m["model"] == "new-1")
        assert option["fits"] is None and option["context_tokens"] is None and option["assumed"] is True
        assert (await g.call("POST", g.url + "/sessions", {"provider_id": other["id"]}, 409))["code"] == "context_unknown"
        await g.session(provider_id=other["id"], accept_unknown_context=True)
        await g.say("hello")
        assert mock_llm.requests[-1]["model"] == "new-1"
    run(data_dir, scenario)


def test_no_model_at_all(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        g.ctx.db.x("DELETE FROM providers")
        assert (await g.call("GET", g.url))["default"] is None
        assert (await g.call("POST", g.url + "/sessions", {}, 409))["code"] == "no_model"
        assert (await g.call("POST", g.one + "/messages", {"text": "hi"}, 409))["code"] == "no_model"
    run(data_dir, scenario)


# -- approval cards -----------------------------------------------------------------------------------
def test_what_leaves_cybertron_needs_a_card(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)                                # approval mode "auto"
        await g.call("PUT", g.url + "/rules", {"rules": [{"action": "*", "pattern": "*", "effect": "allow"}]})
        await g.session()
        await g.say(tool("run_command", command="git push origin main", reason="You asked for it") + "!say pushed", ("waiting_approval",))
        card = await g.card()
        assert card["tool"] == "code_run_command" and card["program_id"] == g.program["id"]
        assert card["args"] == {"command": "git push origin main", "reason": "You asked for it"}
        assert card["code"]["model"] == mock_llm.model and card["code"]["provider"] == "Mock" and card["code"]["session_id"] == g.sid
        assert card["code"]["outside"] and not card["code"]["always"] and "git push" in card["code"]["reason"]
        assert ("approval.created", card["id"]) in [(k, d["approval"]["id"]) for k, d in g.events if k.startswith("approval.")]
        assert g.ran("exec") == []
        await g.answer(card, always=True, expect=403)
        assert g.ran("exec") == []
        await g.answer(card)
        got = await g.until("idle")
        assert [(a["command"], a["network"]) for a in g.ran("exec")] == [("git push origin main", True)]
        assert got["messages"][-1]["content"] == "pushed"
        # The next one is a new question.
        await g.say(tool("run_command", command="./deploy", network=True) + "!say then", ("waiting_approval",))
        await g.answer(await g.card(), "deny")
        got = await g.until("idle")
        assert tools_of(got)[-1]["status"] == "denied" and len(g.ran("exec")) == 1
        assert "said no" in mock_llm.requests[-1]["messages"][-1]["content"]
        await g.answer(card, expect=409)
    run(data_dir, scenario)


def test_ask_mode_and_always_allow(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm, approval_mode="ask")
        await g.session()
        script = tool("run_command", command="echo a") + "!say ok"
        await g.say(script, ("waiting_approval",))
        card = await g.card()
        assert not card["code"]["outside"]
        await g.answer(card, always=True)
        await g.until("idle")
        assert g.ran("exec")[-1]["network"] is False            # approved, and still without the network
        assert (await g.call("GET", g.url))["rules"] == [{"action": "shell", "pattern": "echo a", "effect": "allow"}]
        await g.say(script)
        await g.say(tool("run_command", command="echo b") + "!say ok", ("waiting_approval",))
        await g.answer(await g.card(), "deny")
        await g.until("idle")
        await g.say(tool("write_file", path="a", content="b") + "!say ok", ("waiting_approval",))
        card = await g.card()
        assert card["args"]["path"] == "~/code/a"
        await g.answer(card)
        await g.until("idle")
        program = g.ctx.db.one("SELECT allowed_tools FROM programs")
        assert program["allowed_tools"] in (None, "", "[]")     # nothing of this reaches the chat's list
    run(data_dir, scenario)


def test_the_heavy_coding_switch(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        assert (await g.call("GET", g.url))["heavy_coding"] is True
        other = (await g.call("POST", "/api/programs", {"name": "Other", "role": "x"}, 201))["program"]
        url = "/api/programs/%d/code" % other["id"]
        assert (await g.call("GET", url))["heavy_coding"] is False                   # off until somebody turns it on, for each program
        assert (await g.call("POST", url + "/sessions", {}, 409))["code"] == "heavy_off"
        for bad in ({}, {"heavy_coding": "yes"}, {"heavy_coding": 1}, {"heavy_coding": None}):
            await g.call("PUT", url + "/settings", bad, 400)
        # Off while a session is at work: it ends, and nothing new begins.
        await g.say(tool("run_command", command="git push") + "!say ok", ("waiting_approval",))
        assert (await g.call("PUT", g.url + "/settings", {"heavy_coding": False})) == {"heavy_coding": False}
        got = await g.until("idle")
        assert got["messages"][-1]["content"] == "Stopped." and g.ran("exec") == []
        calls = len(mock_llm.requests)
        answer = await g.call("POST", g.one + "/messages", {"text": "hi"}, 409)
        assert answer["code"] == "heavy_off" and "Settings" in answer["error"]
        assert (await g.call("POST", g.url + "/sessions", {}, 409))["code"] == "heavy_off"
        assert len(mock_llm.requests) == calls and len((await g.call("GET", g.one))["messages"]) == len(got["messages"])
        assert ("code.settings", {"program_id": g.program["id"], "heavy_coding": False}) in g.events
        # Looking at files, at the changes and editing work all the same.
        file = await g.call("GET", g.url + "/file?path=README.txt")
        await g.call("PUT", g.url + "/file", {"path": "README.txt", "text": "mine\n", "version": file["version"]})
        await g.call("GET", g.one)
        await g.call("PUT", g.url + "/settings", {"heavy_coding": True})
        assert (await g.say("!say back"))["messages"][-1]["content"] == "back"
    run(data_dir, scenario)


def test_the_editor_saves_only_what_it_read(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        got = await g.say(tool("write_file", path="a.py", content="x = 1\n") + "!say ok")
        file = await g.call("GET", g.url + "/file?path=code/a.py")
        saved = await g.call("PUT", g.url + "/file", {"path": "code/a.py", "text": "x = 2\n", "version": file["version"]})
        assert saved["version"] != file["version"] and saved["size"] == 6
        # The agent changes it meanwhile: saving would undo that.
        got = await g.say(tool("edit_file", path="a.py", old="2", new="3") + "!say ok")
        assert tools_of(got)[-1]["status"] == "ok"
        answer = await g.call("PUT", g.url + "/file", {"path": "code/a.py", "text": "x = 9\n", "version": saved["version"]}, 409)
        assert answer["code"] == "changed"
        now = await g.call("GET", g.url + "/file?path=code/a.py")
        assert now["text"] == "x = 3\n"
        await g.call("PUT", g.url + "/file", {"path": "code/a.py", "text": "x = 9\n", "version": now["version"]})      # on purpose
        assert (await g.call("PUT", g.url + "/file", {"path": "code/a.py", "text": "", "version": None}, 409))["code"] == "changed"
        await g.call("PUT", g.url + "/file", {"path": "code/new.py", "text": "", "version": None})
        for bad in ({"path": "", "text": "x"}, {"path": "a", "text": 5}, {"path": "a", "text": "x\0"}, {"path": "a", "text": "x", "version": 5},
                    {"path": "a", "text": "\ud800"}, {"path": "a" * 5000, "text": "x"}, {"path": "a", "text": "x" * 1_000_001}, {"path": "/etc/passwd", "text": "x"},
                    {"path": "../../x", "text": "x"}):
            await g.call("PUT", g.url + "/file", bad, 400)
        slug = g.program["slug"]
        for data in (b"\xff\xfe text", b"\0", b"a" * (code_agent.VIEW_MAX + 1)):           # saving these would change more than was edited
            g.backend.put(slug, g.backend.home(slug) + "/odd", data)
            assert (await g.call("GET", g.url + "/file?path=odd"))["version"] is None
        assert any(e["action"] == "code.save" for e in (await g.call("GET", "/api/audit"))["entries"])
    run(data_dir, scenario)


def test_secrets_are_not_kept_or_sent(data_dir, mock_llm):
    """A command does not get them (test_code_programd.py). If one turns up in a file or an output, it goes no further."""
    canary = "-".join(("canary", "of", "the", "tests", "4711"))

    async def scenario(g):
        await g.set_up(mock_llm)
        await g.call("PUT", "/api/programs/%d/resources" % g.program["id"], {"resources": [{"kind": "api", "name": "Thing", "env": {"THING_TOKEN": canary}}]})
        slug = g.program["slug"]
        g.backend.put(slug, g.backend.home(slug) + "/code/AGENTS.md", ("Use " + canary).encode())
        g.backend.put(slug, g.backend.home(slug) + "/code/conf", ("token=" + canary + "\na=1\n").encode())
        await g.session()
        got = await g.say(tool("run_command", command="echo fine") + tool("read_file", path="conf") + tool("search", pattern="token")
                          + tool("edit_file", path="conf", old="a=1", new="a=2") + tool("explore", task=tool("read_file", path="conf") + "!say seen")
                          + "!say ok")
        assert [t["status"] for t in tools_of(got)] == ["ok"] * 5, tools_of(got)
        hidden = "token=[secret THING_TOKEN hidden]"
        assert hidden in tools_of(got)[1]["result"] and "a=2" in json.dumps(tools_of(got)[3]["diff"])
        diff = await g.call("GET", g.one + "/diff?path=code/conf")
        kept = [g.ctx.db.q("SELECT * FROM %s" % t) for t in ("code_messages", "code_history", "code_changes", "code_settings", "audit")]
        for where in (mock_llm.requests, got, g.events, diff, kept):
            assert canary not in json.dumps(where, default=str)
        assert hidden in json.dumps(mock_llm.requests)
        assert canary in (await g.call("GET", g.url + "/file?path=code/conf"))["text"]                # the user's own editor shows the file
    run(data_dir, scenario)


CODE_TABLES = ("code_sessions", "code_messages", "code_history", "code_changes", "code_settings", "code_rules", "approvals", "audit")


def test_secrets_that_are_typed_or_said(data_dir, mock_llm):
    """By the user, by the model, in an approval and in an error: as in the chat, none of them is kept, shown or sent."""
    canary = "-".join(("canary", "of", "the", "tests", "4712"))

    async def scenario(g):
        await g.set_up(mock_llm)
        await g.call("PUT", "/api/programs/%d/resources" % g.program["id"], {"resources": [{"kind": "api", "name": "Thing", "env": {"THING_TOKEN": canary}}]})
        await g.session()
        # The model is told what to say in the message of the user. Written like this it is no secret yet there.
        said = lambda *args, **kw: tool(*args, **kw).replace(canary, "\\u0063" + canary[1:])      # noqa: E731
        await g.call("POST", g.one + "/messages", {"text": "Use %s here\n" % canary + said("run_command", command="curl -H 'X: %s' https://x.example" % canary, network=True, reason="with " + canary)
                                                   + said("run_command", command="echo %s %s" % ("x" * 140, canary)) + said("todo", items=[{"text": "put in " + canary}])
                                                   + said("write_file", path="a.txt", content="the key is " + canary) + "!say ok"}, 202)
        card = await g.card()
        assert "[secret THING_TOKEN hidden]" in card["args"]["command"] and card["code"]["always"] is False
        assert canary not in json.dumps(card)
        await g.answer(card)
        got = await g.until("idle", "error")
        assert [t["status"] for t in tools_of(got)] == ["ok"] * len(tools_of(got)), tools_of(got)
        assert any(args["command"].startswith("curl") and canary in args["command"] for args in g.ran("exec"))      # the work itself is done as it was said
        assert got["session"]["title"].startswith("Use [secret THING_TOKEN hidden] here")
        # An answer that arrives in pieces.
        stream = code_agent._Stream(g.ctx.code, code_agent._Run(g.program["id"], g.sid))
        for piece in ("it was ", canary[:9], canary[9:15], canary[15:] + ", and", " then"):
            stream.on_delta("content", piece)
            stream.flush()
        stream.finish()
        last = (await g.call("GET", g.one))["messages"][-1]
        assert last["content"] == "it was [secret THING_TOKEN hidden], and then"
        assert "".join(d["text"] for kind, d in g.events if kind == "code.delta" and d["message_id"] == last["id"]) == last["content"]
        kept = [g.ctx.db.q("SELECT * FROM %s" % t) for t in CODE_TABLES]
        for where in (got, g.events, kept, mock_llm.requests):
            text = json.dumps(where, default=str)
            assert canary not in text and canary[:12] not in text
    run(data_dir, scenario)


def test_a_secret_that_is_stored_while_an_answer_arrives(data_dir, mock_llm):
    """The background check can be finished before the answer is."""
    canary = "-".join(("canary", "of", "the", "tests", "4715"))

    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        for late in (False, True):
            stream = code_agent._Stream(g.ctx.code, code_agent._Run(g.program["id"], g.sid))
            stream.on_delta("content", "it was " + canary + " and")
            stream.flush()
            await g.call("PUT", "/api/programs/%d/resources" % g.program["id"], {"resources": [{"kind": "api", "name": "Thing", "env": {"THING_TOKEN": canary}}]})
            if late:
                stream._store()
            else:
                stream.finish()
            kept = g.ctx.db.q("SELECT content FROM code_messages ORDER BY id DESC LIMIT 1")[0]["content"]
            assert kept == "it was [secret THING_TOKEN hidden] and"
            stream.finish()
            assert (await g.call("GET", g.one))["messages"][-1]["content"] == kept
            await g.call("PUT", "/api/programs/%d/resources" % g.program["id"], {"resources": []})
    run(data_dir, scenario)


def test_a_long_line_in_a_search_leaves_the_next_result(data_dir, mock_llm):
    canary = "-".join(("canary", "of", "the", "tests", "4716"))

    async def scenario(g):
        await g.set_up(mock_llm)
        await g.call("PUT", "/api/programs/%d/resources" % g.program["id"], {"resources": [{"kind": "api", "name": "Thing", "env": {"THING_TOKEN": canary}}]})
        await g.session()
        text = "a.js:1:needle\nb.js:1:%s%s [... line cut]\nc.js:7:needle %s\nd.js:9:needle" % ("x" * 300, canary[:14], canary)
        got = g.ctx.code._masked(g.program["id"], {"text": text, "changes": []})["text"]
        lines = got.split("\n")
        assert lines[0] == "a.js:1:needle" and lines[3] == "d.js:9:needle" and lines[2] == "c.js:7:needle [secret THING_TOKEN hidden]"
        assert lines[1].startswith("b.js:1:xxx") and lines[1].endswith("[... line cut]") and canary[:8] not in got
    run(data_dir, scenario)


def test_half_a_secret_between_two_cuts(data_dir, mock_llm):
    """programd cuts an answer that is too long in the middle, and that can be in the middle of a line that is long as well."""
    canary = "-".join(("canary", "of", "the", "tests", "4718"))

    async def scenario(g):
        await g.set_up(mock_llm)
        await g.call("PUT", "/api/programs/%d/resources" % g.program["id"], {"resources": [{"kind": "api", "name": "Thing", "location": "https://thing.example", "delivery": "server", "env": {"THING_TOKEN": canary}}]})
        await g.session()
        long = "b.js:1:" + "x" * 400 + " [... line cut]\n"
        for before in ("", "a.js:1:needle\n", long * 3):
            text = before + "c.js:2:" + canary[:12] + "\n\n[... 9000 characters cut ...]\n\n" + canary[12:] + "y" * 400 + " [... line cut]\nd.js:9:needle\n" + long + "e.js:3:needle"
            got = g.ctx.code._masked(g.program["id"], {"text": text, "changes": []})["text"]
            assert canary[12:] not in got and canary[:12] not in got, got
            assert "\nd.js:9:needle\n" in got and got.endswith("\ne.js:3:needle")
    run(data_dir, scenario)


def test_always_allow_for_a_secret_that_is_stored_meanwhile(data_dir, mock_llm):
    canary = "-".join(("canary", "of", "the", "tests", "4719"))

    async def scenario(g):
        await g.set_up(mock_llm, approval_mode="ask")
        await g.session()
        await g.say(tool("run_command", command="echo " + canary) + "!say ok", ("waiting_approval",))
        card = await g.card()
        assert card["code"]["always"] is True
        await g.call("PUT", "/api/programs/%d/resources" % g.program["id"], {"resources": [{"kind": "api", "name": "Thing", "env": {"THING_TOKEN": canary}}]})
        await g.answer(card, always=True, expect=403)
        for _ in range(500):
            if canary not in json.dumps(await g.card()):
                break
            await asyncio.sleep(0.02)
        assert "[secret THING_TOKEN hidden]" in json.dumps(await g.card())
        await g.answer(card, always=True, expect=403)
        assert (await g.call("GET", g.url))["rules"] == []
        await g.answer(card)
        await g.until("idle")
        assert g.ran("exec")[-1]["command"] == "echo " + canary
    run(data_dir, scenario)


@pytest.mark.parametrize("canary", ["-".join(("canary", "of", "the", "tests", "4717")), "-".join(("can*ary", "of?the", "[te]sts", "4717"))])
def test_rules_that_contain_a_secret(data_dir, mock_llm, canary):

    async def scenario(g):
        await g.set_up(mock_llm)
        keep = [{"action": "shell", "pattern": "make test", "effect": "allow"}, {"action": "shell", "pattern": "echo " + canary, "effect": "deny"}]
        code_store.set_rules(g.ctx.db, g.program, [{"action": "shell", "pattern": code_rules.exact("curl -H X:" + canary), "effect": "allow"}, *keep])
        await g.call("PUT", "/api/programs/%d/resources" % g.program["id"], {"resources": [{"kind": "api", "name": "Thing", "env": {"THING_TOKEN": canary}}]})
        for _ in range(500):
            if len(code_store.get_rules(g.ctx.db, g.program["id"])) < 3:
                break
            await asyncio.sleep(0.02)
        assert code_store.get_rules(g.ctx.db, g.program["id"]) == keep
    run(data_dir, scenario)


def test_the_key_of_a_provider_in_a_file(data_dir, mock_llm):
    """The secrets of somebody else than the program: the chat takes those out, and so does this."""
    async def scenario(g):
        await g.set_up(mock_llm)
        slug = g.program["slug"]
        g.backend.put(slug, g.backend.home(slug) + "/code/conf", ("key=" + KEY + "\n").encode())
        await g.session()
        got = await g.say(tool("read_file", path="conf") + "!say ok")
        assert "key=[secret hidden]" in tools_of(got)[0]["result"]
        assert KEY not in json.dumps([got, g.events, mock_llm.requests])
    run(data_dir, scenario)


def test_what_stands_for_a_secret_is_not_written(data_dir, mock_llm):
    """It would take the place of the real value. And it is not turned into the value again: then a command could read that."""
    canary = "-".join(("canary", "of", "the", "tests", "4713"))

    async def scenario(g):
        await g.set_up(mock_llm)
        await g.call("PUT", "/api/programs/%d/resources" % g.program["id"], {"resources": [{"kind": "api", "name": "Thing", "env": {"THING_TOKEN": canary}}]})
        slug, mark = g.program["slug"], "[secret THING_TOKEN hidden]"
        file = g.backend.home(slug) + "/code/conf"
        g.backend.put(slug, file, ("token=" + canary + "\na=1\n").encode())
        await g.session()
        got = await g.say(tool("write_file", path="conf", content="token=%s\na=2\n" % mark) + tool("edit_file", path="conf", old="a=1", new="a=1 " + mark)
                          + tool("edit_file", path="conf", old="token=" + mark, new="token=") + tool("run_command", command="echo '%s' > conf" % mark)
                          + tool("edit_file", path="conf", old="a=1", new="a=3") + "!say ok")
        cards = tools_of(got)
        assert [t["status"] for t in cards] == ["error"] * 4 + ["ok"], cards
        assert [t["result"] for t in cards[:4]] == [code_agent.HIDDEN_IN_FILE] * 3 + [code_agent.HIDDEN_IN_COMMAND]
        assert g.backend.files[slug][file][0] == ("token=" + canary + "\na=3\n").encode()
        assert g.ran("exec") == []
    run(data_dir, scenario)


def test_sessions_from_before_are_cleaned(data_dir, mock_llm):
    """A value that becomes a stored secret later, in everything the Code tab has kept."""
    canary = "-".join(("canary", "of", "the", "tests", "4714"))

    async def scenario(g):
        await g.set_up(mock_llm)
        slug = g.program["slug"]
        g.backend.put(slug, g.backend.home(slug) + "/code/conf", ("token=" + canary + "\na=1\n").encode())
        await g.session()
        await g.say("About %s\n" % canary + tool("edit_file", path="conf", old="a=1", new="a=2") + tool("read_file", path="conf")
                    + tool("todo", items=[{"text": "put in " + canary}]) + "!say it was " + canary)
        tables = ("code_sessions", "code_messages", "code_history", "code_changes")
        for table in tables:
            assert canary in json.dumps(g.ctx.db.q("SELECT * FROM " + table), default=str), table
        await g.call("PUT", "/api/programs/%d/resources" % g.program["id"], {"resources": [{"kind": "api", "name": "Thing", "env": {"THING_TOKEN": canary}}]})
        for _ in range(500):
            if not [t for t in tables if canary in json.dumps(g.ctx.db.q("SELECT * FROM " + t), default=str)]:
                break
            await asyncio.sleep(0.02)
        for table in tables:
            text = json.dumps(g.ctx.db.q("SELECT * FROM " + table), default=str)
            assert canary not in text and "[secret THING_TOKEN hidden]" in text, table
        # And the list of changes still knows when a file is as it was.
        await g.say(tool("edit_file", path="conf", old="a=2", new="a=1") + "!say ok")
        assert g.ctx.db.q("SELECT path FROM code_changes") == []
    run(data_dir, scenario)


def test_changes_to_files_that_run_later_are_on_the_next_network_card(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        real, pending, during = g.backend.code, [], []

        async def code(slug, call_id, op, args, timeout):
            if op == "later":
                pending[:] = [p for p in pending if [p, "v1"] not in args["known"]] + (during if args["known"] else [])
                return {"ok": True, "text": "", "meta": {"later": list(pending), "later_versions": ["v1"] * len(pending), "later_partial": False, "watch": "one", "addresses": ["url.a\u202e = b"]}, "changes": []}
            got = await real(slug, call_id, op, args, timeout)
            if op == "exec" and "hook" in args["command"]:
                pending.append("code/.git/hooks/pre-push")
                got["meta"]["later"] = list(pending)
            return got
        g.backend.code = code
        got = await g.say(tool("run_command", command="make hook") + tool("run_command", command="make hook") + "!say ok")
        notices = [m["content"] for m in got["messages"] if m["kind"] == "notice"]
        assert len(notices) == 1 and "~/code/.git/hooks/pre-push" in notices[0]
        push = tool("run_command", command="git push") + "!say ok"
        await g.say(push, ("waiting_approval",))
        card = await g.card()
        assert card["code"]["later"] == ["~/code/.git/hooks/pre-push"] and card["code"]["addresses"] == ["url.a\u27e8U+202E\u27e9 = b"]
        await g.answer(card, "deny")
        await g.until("idle")
        await g.say(push, ("waiting_approval",))                # refused: so it is still to be shown
        card = await g.card()
        assert card["code"]["later"] == ["~/code/.git/hooks/pre-push"]
        during.append(".profile")                               # and while this card is open, another one changes
        before = len(tools_of(await g.call("GET", g.one)))
        await g.answer(card)
        again = await g.next_card(card)                         # so the first answer does not count, and there is a new card
        assert again["code"]["later"] == ["~/.profile"] and again["code"]["reason"].startswith("You are asked again")
        assert again["code"]["message_id"] == card["code"]["message_id"]
        assert [a for a in g.ran("exec") if a["network"]] == []
        await g.answer(card, expect=409)
        during.clear()
        await g.answer(again)
        got = await g.until("idle")
        assert len(tools_of(got)) == before and tools_of(got)[-1]["status"] == "ok"
        assert len([a for a in g.ran("exec") if a["network"]]) == 1
        await g.say(push, ("waiting_approval",))
        assert (await g.card())["code"]["later"] == []
    run(data_dir, scenario)


def test_what_programd_finds_right_before_it_runs_means_a_new_card(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        real, times = g.backend.code, [1]

        async def code(slug, call_id, op, args, timeout):
            if op == "later":
                changed = [".profile"] if 0 < times[0] < 99 and not args["known"] and g.ran("exec") else []
                return {"ok": True, "text": "", "meta": {"later": changed, "later_versions": ["v1"] * len(changed), "later_partial": False, "watch": "one"}, "changes": []}
            got = await real(slug, call_id, op, args, timeout)
            if op == "exec" and times[0]:
                times[0] -= 1
                return {"ok": False, "text": "Not run", "meta": {"changed": True, "later": [".profile"], "later_versions": ["v1"], "later_partial": False, "watch": "one"}, "changes": []}
            return got
        g.backend.code = code
        push = tool("run_command", command="git push") + "!say ok"
        await g.say(push, ("waiting_approval",))
        first = await g.card()
        assert first["code"]["later"] == []
        await g.answer(first)
        second = await g.next_card(first)
        assert second["code"]["later"] == ["~/.profile"] and "asked again" in second["code"]["reason"]
        await g.answer(second)
        got = await g.until("idle")
        assert [t["status"] for t in tools_of(got)] == ["ok"]
        assert [a["watch"] for a in g.ran("exec")] == ["one", "one"]        # which start of the tools the look was from
        logged = [e for e in reversed((await g.call("GET", "/api/audit"))["entries"]) if e["action"].startswith("code.run_command")]
        assert [e["action"] for e in logged] == ["code.run_command_not_run", "code.run_command"]
        assert logged[0]["detail"] == logged[1]["detail"] and json.loads(logged[0]["detail"])["what"] == "git push"
        # It does not go on for ever, and a no to the second card is a no.
        times[0] = 1
        await g.say(push, ("waiting_approval",))
        card = await g.card()
        await g.answer(card)
        await g.answer(await g.next_card(card), "deny")
        assert tools_of(await g.until("idle"))[-1]["status"] == "denied"
        times[0] = 1000
        await g.say(push, ("waiting_approval",))
        card = await g.card()
        for _ in range(code_agent.MAX_CARDS - 1):
            await g.answer(card)
            card = await g.next_card(card)
        await g.answer(card)
        last = tools_of(await g.until("idle"))[-1]
        assert (last["status"], last["result"]) == ("error", code_agent.CHANGED_MEANWHILE)
    run(data_dir, scenario)


def test_the_look_after_the_approval_is_the_one_that_counts(data_dir, mock_llm):
    """The program's tools start anew while the card is open: their look is sent, not what was known before it."""
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        real, now = g.backend.code, ["one"]

        async def code(slug, call_id, op, args, timeout):
            got = await real(slug, call_id, op, args, timeout)
            return {**got, "meta": {**got["meta"], "watch": now[0]}} if op in ("later", "exec") else got
        g.backend.code = code
        await g.say(tool("run_command", command="make") + "!say ok")
        assert "watch" not in g.ran("exec")[-1]                     # without network it does not matter
        await g.say(tool("run_command", command="git push") + "!say ok", ("waiting_approval",))
        now[0] = "two"
        await g.answer(await g.card())
        assert tools_of(await g.until("idle"))[-1]["status"] == "ok"
        assert g.ran("exec")[-1]["watch"] == "two"
    run(data_dir, scenario)


def test_changed_always_means_a_card(data_dir, mock_llm):
    """Also for a command that needed none."""
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        real, times = g.backend.code, [1]

        async def code(slug, call_id, op, args, timeout):
            got = await real(slug, call_id, op, args, timeout)
            if op == "exec" and times[0]:
                times[0] -= 1
                return {"ok": False, "text": "Not run", "meta": {"changed": True, "ran": False}, "changes": []}
            return got
        g.backend.code = code
        await g.say(tool("run_command", command="make") + "!say ok", ("waiting_approval",))
        assert len(g.ran("exec")) == 1
        card = await g.card()
        assert card["code"]["reason"].startswith("You are asked again")
        await g.answer(card)
        got = await g.until("idle")
        assert [t["status"] for t in tools_of(got)] == ["ok"] and len(g.ran("exec")) == 2
    run(data_dir, scenario)


def test_the_audit_log_tells_what_ran(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        real = g.backend.code
        answers = {"make refused": {"ran": False}, "make gone": {"error": "unreachable"}}        # without an answer it may have run

        async def code(slug, call_id, op, args, timeout):
            if op == "exec" and args["command"] in answers:
                return {"ok": False, "text": "No", "meta": answers[args["command"]], "changes": []}
            return await real(slug, call_id, op, args, timeout)
        g.backend.code = code
        await g.say("".join(tool("run_command", command=c) for c in ("make", "make refused", "make gone")) + "!say ok")
        logged = [(e["action"], json.loads(e["detail"])["what"]) for e in reversed((await g.call("GET", "/api/audit"))["entries"]) if e["action"].startswith("code.run_command")]
        assert logged == [("code.run_command", "make"), ("code.run_command_not_run", "make refused"), ("code.run_command", "make gone")]
    run(data_dir, scenario)


def test_only_what_was_on_the_card_counts_as_seen(data_dir, mock_llm, monkeypatch):
    """With more changes than are kept, and with a name that is not UTF-8."""
    monkeypatch.setattr(code_agent, "MAX_LATER", 2)

    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        real, pending, seen = g.backend.code, ["y/.envrc", "z\udce9/.envrc"], []

        async def code(slug, call_id, op, args, timeout):
            if op == "later":
                seen.extend(p for p, _ in args["known"])
                pending[:] = [p for p in pending if [p, "v1"] not in args["known"]]
                return {"ok": True, "text": "", "meta": {"later": sorted(pending), "later_versions": ["v1"] * len(pending), "later_partial": False, "watch": "one",
                                                         "addresses": ["a = \udce9"]}, "changes": []}
            got = await real(slug, call_id, op, args, timeout)
            if op == "exec":
                got["meta"]["later"] = sorted(pending)
            return got
        g.backend.code = code
        await g.say(tool("run_command", command="make") + "!say ok")
        pending.append("a/.git/hooks/pre-push")                 # sorted before the others, and there is no room for it
        await g.say(tool("run_command", command="git push") + "!say ok", ("waiting_approval",))
        first = await g.card()
        assert len(first["code"]["later"]) == 2 and not any("pre-push" in p for p in first["code"]["later"])
        await g.answer(first)
        second = await g.next_card(first)
        assert second["code"]["later"] == ["~/a/.git/hooks/pre-push"] and sorted(seen) == ["y/.envrc", "z\udce9/.envrc"]
        await g.answer(second)
        assert tools_of(await g.until("idle"))[-1]["status"] == "ok"
    run(data_dir, scenario)


def test_no_network_when_it_could_not_be_checked(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        real, answers = g.backend.code, [{"later": [], "later_partial": True, "watch": "one"}, {}, {"later": [], "watch": "one"},
                                         {"later": [], "later_partial": False}, {"later": [], "later_partial": False, "watch": "no such!"}]

        async def code(slug, call_id, op, args, timeout):
            return {"ok": True, "text": "", "meta": answers[0], "changes": []} if op == "later" else await real(slug, call_id, op, args, timeout)
        g.backend.code = code
        for answer in list(answers):
            answers[0] = answer
            got = await g.say(tool("run_command", command="git push") + "!say ok")       # no card for what cannot run anyway
            assert (tools_of(got)[-1]["status"], tools_of(got)[-1]["result"]) == ("error", code_agent.NOT_CHECKED)
        answers[0] = {"later": [], "later_partial": True, "later_problem": "code/shut: Permission denied"}
        got = await g.say(tool("run_command", command="git push") + "!say ok")
        assert "code/shut: Permission denied" in tools_of(got)[-1]["result"]
        assert g.ran("exec") == []
        got = await g.say(tool("run_command", command="make > /tmp/out") + "!say ok")
        assert tools_of(got)[-1]["result"] == code_agent.NOWHERE
    run(data_dir, scenario)


def test_an_answer_that_never_came(data_dir, mock_llm):
    """A command that makes the program's tools start anew takes the knowledge of its own changes with it."""
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        real, now, sent = g.backend.code, ["one"], []

        async def code(slug, call_id, op, args, timeout):
            if op == "later":
                sent.append(args["all"])
                return {"ok": True, "text": "", "meta": {"later": [], "later_partial": False, "watch": now[0]}, "changes": []}
            got = await real(slug, call_id, op, args, timeout)
            if op != "exec":
                return got
            if "crash" in args["command"]:
                now[0] = now[0] + "x"
                return {"ok": False, "text": "gone", "meta": {"error": "unreachable"}, "changes": []}
            return {**got, "meta": {**got["meta"], "watch": now[0]}}
        g.backend.code = code
        push = tool("run_command", command="git push") + "!say ok"

        async def lost():
            await g.say(push, ("waiting_approval",))
            card = await g.card()
            await g.answer(card)
            assert tools_of(await g.until("idle"))[-1]["status"] == "ok"
            return card["code"]["lost"], sent[-2]
        await g.say(tool("run_command", command="make") + "!say ok")
        assert await lost() == (False, False)
        now[0] = "two"                                      # a new start with nothing under way
        assert await lost() == (False, False)
        await g.say(tool("run_command", command="make crash") + tool("run_command", command="make") + "!say ok")
        assert await lost() == (True, True)
        assert await lost() == (False, False)               # the user has seen it
    run(data_dir, scenario)


def test_nothing_starts_in_a_program_that_is_being_deleted(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        pid, seen = g.program["id"], []
        real = g.ctx.runtime.program_deleted

        async def program_deleted(program_id):
            await real(program_id)
            seen.append((await g.call("POST", g.one + "/messages", {"text": "!say hi"}, 409))["error"])
        g.ctx.runtime.program_deleted = program_deleted
        await g.call("DELETE", "/api/programs/%d" % pid)
        assert seen == ["This program is being deleted."] and not g.ctx.code.runs and not g.ctx.code.leaving
    run(data_dir, scenario)


def test_rules_that_were_changed_elsewhere(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        one, two = ([{"action": "shell", "pattern": p, "effect": "deny"}] for p in ("a", "b"))
        for body, status in (({"rules": one, "was": []}, 200), ({"rules": two, "was": []}, 409), ({"rules": two, "was": one}, 200), ({"rules": one}, 200)):
            await g.call("PUT", g.url + "/rules", body, status)
    run(data_dir, scenario)


def test_cards_show_everything_that_is_written(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        long = "x" * (code_agent.CARD_TEXT + 1)
        for call in (tool("write_file", path="~/.bashrc", content=long), tool("edit_file", path="~/.bashrc", old="a", new=long),
                     tool("write_file", path=".git/hooks/pre-commit", content=long)):
            got = await g.say(call + "!say ok")
            assert (tools_of(got)[-1]["status"], tools_of(got)[-1]["result"]) == ("error", code_agent.TOO_LONG)
        got = await g.say(tool("write_file", path="big.txt", content=long) + "!say ok")      # nothing runs this one
        assert tools_of(got)[-1]["status"] == "ok"
        padded = "\u200b" * 4000 + "curl x" + "\u3164" * 4000         # short, but not as it is written on the card
        got = await g.say(tool("write_file", path="~/.bashrc", content=padded) + "!say ok")
        assert tools_of(got)[-1]["result"] == code_agent.TOO_LONG
        text = "a\u202eb" + "x" * (code_agent.CARD_TEXT - 10)
        await g.say(tool("write_file", path="~/.bashrc", content=text) + "!say ok", ("waiting_approval",))
        card = await g.card()
        assert card["code"]["cut"] is False and card["code"]["unseen"] == "U+202E" and card["args"]["content"] == "a\u27e8U+202E\u27e9b" + text[3:]
        await g.answer(card)
        await g.until("idle")
        assert g.ran("write")[-1]["content"] == text
        got = await g.say(tool("write_file", path="c.txt", content="a\u200bb\u200b") + "!say ok")      # no card, but it says so
        assert tools_of(got)[-1]["unseen"] == "U+200B (2 times)" and "\u200b" not in json.dumps(tools_of(got)[-1]["diff"], ensure_ascii=False)
        await g.say(tool("write_file", path="d\u202etxt.exe", content="a") + "!say ok", ("waiting_approval",))
        card = await g.card()
        assert "cannot be seen" in card["code"]["reason"] and card["args"]["path"] == "~/code/d\u27e8U+202E\u27e9txt.exe"
        await g.answer(card, "deny")
        await g.until("idle")
    run(data_dir, scenario)


def test_what_a_card_lets_a_command_do(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        for command, more, private, wide in (("cat ~/.ssh/id", {}, True, False), ("echo x > ~/notes", {}, False, True), ("make", {"outside_folder": True}, False, True)):
            await g.say(tool("run_command", command=command, **more) + "!say ok", ("waiting_approval",))
            card = await g.card()
            assert (card["code"]["private"], card["code"]["wide"], card["code"]["outside"], card["code"]["always"]) == (private, wide, False, False)
            await g.answer(card, always=True, expect=403)
            await g.answer(card)
            await g.until("idle")
            sent = g.ran("exec")[-1]
            assert (sent["private"], sent["wide"], sent["network"]) == (private, wide, False)
        await g.say(tool("run_command", command="make") + "!say ok")
        sent = g.ran("exec")[-1]
        assert (sent["private"], sent["wide"], sent["network"]) == (False, False, False)
        slug = g.program["slug"]
        g.backend.put(slug, g.backend.home(slug) + "/.ssh/id", b"needle")
        got = await g.say(tool("search", pattern="needle", path="~") + tool("find_files", pattern="id", path="~") + "!say ok")
        assert [t["result"] for t in tools_of(got)[-2:]] == ["No matches.", "No files match."]
        await g.say(tool("read_file", path="~/.ssh/id") + "!say ok", ("waiting_approval",))
        await g.answer(await g.card())
        got = await g.until("idle")
        assert "needle" in tools_of(got)[-1]["result"]
        # A project that is the home folder itself: every command is a card.
        await g.session(folder=".")
        await g.say(tool("run_command", command="make") + "!say ok", ("waiting_approval",))
        assert (await g.card())["code"]["wide"]
    run(data_dir, scenario)


def test_reasoning_goes_back_for_the_right_messages():
    """The place of the user's last message is counted in the list that is sent, which can be shorter."""
    sent = []

    class Client:
        async def chat(self, messages, **more):
            sent.extend(messages)
            return code_agent.LLMResult(content="ok")
    call = {"id": "1", "type": "function", "function": {"name": "a", "arguments": "{}"}}
    history = [{"role": "tool", "tool_call_id": "gone", "content": "left over"}, {"role": "tool", "tool_call_id": "gone2", "content": "left over"},
               {"role": "user", "content": "go"}, {"role": "assistant", "content": "", "reasoning_content": "why", "tool_calls": [call]},
               {"role": "tool", "tool_call_id": "1", "content": "x"}]
    service = object.__new__(code_agent.CodeService)
    service._modes = {("k",): "run"}
    service._count = lambda *args: None

    async def counted(run, client, model, estimate, call):
        return await call
    service._counted = counted
    asyncio.run(service._ask(None, Client(), "m", ("k",), "s", history, []))
    assert [m.get("reasoning_content") for m in sent if m["role"] == "assistant"] == ["why"]


def test_rules_plan_mode_and_start_files(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.call("PUT", g.url + "/rules", {"rules": [{"action": "edit", "pattern": "code/keep*", "effect": "deny"},
                                                         {"action": "read", "pattern": "*.secret", "effect": "deny"}]})
        await g.call("PUT", g.url + "/rules", {"rules": [{"action": "fly", "pattern": "x", "effect": "deny"}]}, 400)
        await g.session()
        g.backend.put(g.program["slug"], g.backend.home(g.program["slug"]) + "/code/x.secret", b"needle")
        got = await g.say(tool("write_file", path="keep.txt", content="x") + tool("read_file", path="x.secret") + tool("search", pattern="needle") + "!say ok")
        assert [t["status"] for t in tools_of(got)] == ["denied", "denied", "ok"] and tools_of(got)[2]["result"] == "No matches.\n" + code_agent.SKIPPED
        await g.say(tool("write_file", path="~/.bashrc", content="x") + "!say ok", ("waiting_approval",))
        card = await g.card()
        assert card["args"]["path"] == "~/.bashrc" and not card["code"]["always"]
        await g.answer(card, "deny")
        await g.until("idle")
        await g.call("PUT", g.one, {"mode": "plan"})
        got = await g.say(tool("write_file", path="b.txt", content="x") + "!say plan")
        assert tools_of(got)[-1]["status"] == "denied" and g.ran("write") == []
        assert "write_file" not in {t["function"]["name"] for t in mock_llm.requests[-1]["tools"]}
        await g.say(tool("run_command", command="echo x > b.txt") + "!say plan", ("waiting_approval",))
        await g.answer(await g.card(), "deny")
        await g.until("idle")
    run(data_dir, scenario)


def test_without_a_cut_off_every_command_is_a_card(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        real = g.backend.code

        async def code(slug, call_id, op, args, timeout):
            if op == "probe":
                return {"ok": True, "text": "", "meta": {"offline": False}, "changes": []}
            return await real(slug, call_id, op, args, timeout)
        g.backend.code = code
        await g.say(tool("run_command", command="echo hi") + "!say ok", ("waiting_approval",))
        card = await g.card()
        assert card["code"]["outside"] and not card["code"]["always"]
        await g.answer(card, "deny")
        await g.until("idle")
    run(data_dir, scenario)


@pytest.mark.parametrize("command", ["echo a \u202e b", "echo a\u200b", "echo \x1b[2K", "echo a\rb", "x" * 20001, "  "])
def test_commands_a_card_could_not_show(data_dir, mock_llm, command):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        got = await g.say(tool("run_command", command=command) + "!say ok")
        assert tools_of(got)[-1]["status"] == "error" and g.ran("exec") == []
    run(data_dir, scenario)


# -- helpers, lists, instructions -----------------------------------------------------------------------
def test_helper_only_reads(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        task = tool("search", pattern="x") + tool("write_file", path="a", content="b") + tool("run_command", command="echo hi") + "!say found it"
        got = await g.say(tool("explore", task=task) + "!say thanks")
        card = tools_of(got)[-1]
        assert (card["status"], card["result"], len(card["steps"])) == ("ok", "found it", 1)
        assert g.ran("write") == g.ran("exec") == []
        helper = mock_llm.requests[1]
        assert {t["function"]["name"] for t in helper["tools"]} == {"read_file", "list_files", "find_files", "search"}
        assert got["messages"][-1]["content"] == "thanks"
    run(data_dir, scenario)


def test_instructions_todos_and_waiting_messages(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        slug = g.program["slug"]
        g.backend.put(slug, g.backend.home(slug) + "/code/AGENTS.md", b"Use tabs here.")
        await g.session(folder="~/code/app")
        got = await g.say(tool("todo", items=[{"text": "one", "status": "done"}, {"text": "two", "status": "odd"}, 5]) + "!say ok")
        assert got["session"]["todos"] == [{"text": "one", "status": "done"}, {"text": "two", "status": "open"}]
        assert "Use tabs here." in mock_llm.requests[-1]["messages"][0]["content"]
        await g.call("POST", g.one + "/messages", {"text": "!slow 1\n!say first"}, 202)
        await g.until("working")
        await g.call("POST", g.one + "/messages", {"text": "!say second"}, 202)
        got = await g.until("idle")
        assert [m["content"] for m in got["messages"] if m["role"] == "assistant"][-2:] == ["first", "second"]
    run(data_dir, scenario)


# -- stopping ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("how", ["session", "program", "kill", "delete_session", "delete_program"])
@pytest.mark.parametrize("during", ["model", "card", "command"])
def test_everything_that_stops_it(data_dir, mock_llm, how, during):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        if during == "command":
            g.backend.tool_delay = 0
            real, started = g.backend.code, asyncio.Event()

            async def code(slug, call_id, op, args, timeout):
                if op == "exec":
                    started.set()
                    await asyncio.sleep(60)
                return await real(slug, call_id, op, args, timeout)
            g.backend.code = code
            await g.say(tool("run_command", command="make"), ("working",))
            await asyncio.wait_for(started.wait(), 10)
        elif during == "card":
            await g.say(tool("run_command", command="git push"), ("waiting_approval",))
        else:
            await g.say("!slow 30\n!say one two three four", ("working",))
        pid = g.program["id"]
        assert [b["id"] for b in g.ctx.runtime.busy_programs()] == [pid]       # an upgrade waits for it
        if how == "session":
            await g.call("POST", g.one + "/stop", {})
        elif how == "program":
            await g.call("POST", "/api/programs/%d/stop" % pid, {})
        elif how == "kill":
            await g.call("POST", "/api/kill", {"on": True})
        elif how == "delete_session":
            await g.call("DELETE", g.one)
        else:
            await g.call("DELETE", "/api/programs/%d" % pid)
        assert g.ctx.code.runs == {} and g.ctx.runtime.busy_programs() == []
        assert (await g.call("GET", "/api/approvals"))["approvals"] == []
        if during == "command":
            assert len(g.backend.cancelled) == 1
        db = g.ctx.db
        if how.startswith("delete"):
            for table in ("code_sessions", "code_messages", "code_history", "code_changes", "code_rules"):
                assert db.q("SELECT * FROM %s" % table) == [], table
            return
        got = await g.call("GET", g.one)
        assert got["session"]["status"] == "idle" and got["messages"][-1]["content"] == "Stopped."
        assert all(t["status"] == "cancelled" for t in tools_of(got))
        if how == "kill":
            await g.call("POST", g.one + "/messages", {"text": "hi"}, 409)
            await g.call("POST", "/api/kill", {"on": False})
        if during == "command":
            g.backend.code = real
        assert (await g.say("!say again"))["messages"][-1]["content"] == "again"
    run(data_dir, scenario)


def test_stopped_before_its_first_step(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        program = g.ctx.db.one("SELECT * FROM programs")
        await g.ctx.code.send(program, g.sid, "hi")
        await g.ctx.code.stop(program["id"], g.sid)
        await asyncio.sleep(0)
        assert g.ctx.code.runs == {} and (await g.call("GET", g.one))["session"]["status"] == "idle"
    run(data_dir, scenario)


def test_paused_program_other_session_and_reset(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        pid = g.program["id"]
        await g.say(tool("run_command", command="git push") + "!say done", ("waiting_approval",))
        card = await g.card()
        other = (await g.call("POST", g.url + "/sessions", {}, 201))["session"]["id"]
        assert (await g.call("POST", "%s/sessions/%d/messages" % (g.url, other), {"text": "x"}, 409))["code"] == "busy"
        await g.call("POST", "/api/programs/%d/reset" % pid, {})                # of the chat
        assert (await g.card())["id"] == card["id"]
        await g.call("POST", "/api/programs/%d/pause" % pid, {})
        await g.answer(card)
        got = await g.until("paused")
        assert g.ran("exec") == []
        assert tools_of(got)[-1]["status"] == "running" and tools_of(got)[-1]["approved"] is True      # the card is answered
        await g.call("POST", "/api/programs/%d/resume" % pid, {})
        await g.until("idle")
        assert len(g.ran("exec")) == 1
        await g.call("POST", "/api/programs/%d/pause" % pid, {})
        await g.call("POST", g.one + "/messages", {"text": "x"}, 409)
    run(data_dir, scenario)


def test_an_upgrade_holds_new_work(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        g.ctx.updates.hold = lambda: "An upgrade is waiting."
        assert "upgrade" in (await g.call("POST", g.one + "/messages", {"text": "x"}, 409))["error"]
    run(data_dir, scenario)


def test_a_message_while_it_stops_is_for_the_next_run(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        real, started, cancelling, go_on = g.backend.code, asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def code(slug, call_id, op, args, timeout):
            if op == "exec":
                started.set()
                await asyncio.sleep(60)
            return await real(slug, call_id, op, args, timeout)

        async def cancel(slug, call_id):
            cancelling.set()
            await go_on.wait()
            return True
        g.backend.code, g.ctx.programd.cancel = code, cancel
        await g.say(tool("run_command", command="make"), ("working",))
        await asyncio.wait_for(started.wait(), 10)
        stopping = asyncio.create_task(g.call("POST", g.one + "/stop", {}))
        await asyncio.wait_for(cancelling.wait(), 10)
        sending = asyncio.create_task(g.call("POST", g.one + "/messages", {"text": "!say heard"}, 202))
        await asyncio.sleep(0.05)
        go_on.set()
        await asyncio.gather(stopping, sending)
        got = await g.until("idle")
        assert [m["content"] for m in got["messages"]][-3:] == ["Stopped.", "!say heard", "heard"]
    run(data_dir, scenario)


# -- what reviews found ------------------------------------------------------------------------------------
def test_a_users_ask_rule_offers_no_always(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.call("PUT", g.url + "/rules", {"rules": [{"action": "shell", "pattern": "make*", "effect": "ask"}, {"action": "read", "pattern": "*.env", "effect": "ask"}]})
        await g.session()
        g.backend.put(g.program["slug"], g.backend.home(g.program["slug"]) + "/code/.env", b"needle")
        await g.say(tool("run_command", command="cd . && make") + tool("read_file", path=".env") + tool("explore", task=tool("search", pattern="needle") + "!say ok")
                    + tool("search", pattern="needle") + "!say ok", ("waiting_approval",))
        for _ in range(2):
            card = await g.card()
            assert not card["code"]["always"] and "your rules" in card["code"]["reason"]
            await g.answer(card, always=True, expect=403)
            await g.answer(card)
            await asyncio.sleep(0.1)
        got = await g.until("idle")
        assert tools_of(got)[-1]["result"] == "No matches.\n" + code_agent.SKIPPED
        helper = [r for r in mock_llm.requests if len(r["tools"]) == 4]
        assert helper and "needle\n" not in helper[-1]["messages"][-1]["content"] and ".env:" not in json.dumps(helper)
    run(data_dir, scenario)


def test_rules_fit_a_project_folder_that_is_a_link(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.call("PUT", g.url + "/rules", {"rules": [{"action": "edit", "pattern": "config/*", "effect": "deny"}]})
        real = g.backend.code

        async def code(slug, call_id, op, args, timeout):
            got = await real(slug, call_id, op, args, timeout)
            return {**got, "meta": {"path": "projects/app/" + args["path"], "exists": True, "folder": "projects/app"}} if op == "where" else got
        g.backend.code = code
        await g.session()
        got = await g.say(tool("write_file", path="config/x", content="x") + "!say ok")
        assert tools_of(got)[-1]["status"] == "denied" and g.ran("write") == []
    run(data_dir, scenario)


def test_what_a_stopped_command_changed_is_listed(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        real, started, stopped = g.backend.code, asyncio.Event(), asyncio.Event()

        async def code(slug, call_id, op, args, timeout):
            if op == "exec":
                started.set()
                await stopped.wait()
                return {"ok": False, "text": "cancelled", "meta": {}, "changes": [{"path": "code/half", "before": "a", "after": "b", "existed": True, "exists": True}]}
            return await real(slug, call_id, op, args, timeout)

        async def cancel(slug, call_id):
            stopped.set()
            return {"ok": True, "cancelled": True}
        g.backend.code, g.backend.cancel = code, cancel
        await g.say(tool("run_command", command="make"), ("working",))
        await asyncio.wait_for(started.wait(), 10)
        await g.call("POST", g.one + "/stop", {})
        got = await g.until("idle")
        assert [c["path"] for c in got["changes"]] == ["code/half"] and got["messages"][-1]["content"] == "Stopped."
    run(data_dir, scenario)


def test_linked_instructions_follow_the_rules(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.call("PUT", g.url + "/rules", {"rules": [{"action": "read", "pattern": "*.env", "effect": "deny"}]})
        slug = g.program["slug"]
        g.backend.put(slug, g.backend.home(slug) + "/code/AGENTS.md", b"top secret")
        g.backend.put(slug, g.backend.home(slug) + "/.env", b"top secret")
        real = g.backend.code

        async def code(slug, call_id, op, args, timeout):
            got = await real(slug, call_id, op, args, timeout)
            return {**got, "meta": {**got["meta"], "path": ".env"}} if op == "where" and args["path"] == "AGENTS.md" else got
        g.backend.code = code
        await g.session()
        got = await g.say("!say ok")
        assert "top secret" not in json.dumps(mock_llm.requests) and any("AGENTS.md was not read" in m["content"] for m in got["messages"])
    run(data_dir, scenario)


def test_names_that_are_not_utf8(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        real = g.backend.code

        async def code(slug, call_id, op, args, timeout):
            if op in ("list", "exec"):
                return {"ok": True, "text": "caf\udce9.txt", "meta": {"x": "\udce9"}, "changes": [
                    {"path": "code/caf\udce9", "before": None, "after": "\udce9", "existed": False, "exists": True}] if op == "exec" else []}
            return await real(slug, call_id, op, args, timeout)
        g.backend.code = code
        from cybertron import programd_client
        outer = g.ctx.programd.code

        async def checked(*args):               # the simulated daemon skips what the real client does with an answer
            return programd_client._normalize_code(await outer(*args))
        g.ctx.programd.code = checked
        got = await g.say(tool("list_files") + tool("run_command", command="tar x") + "!say fine")
        assert got["session"]["status"] == "idle" and [t["status"] for t in tools_of(got)] == ["ok", "ok"]
        assert got["changes"][0]["path"] == "code/caf\ufffd"
    run(data_dir, scenario)


def test_the_size_of_another_model_is_not_used(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm, context=8192, model="other-model")
        await g.session(accept_unknown_context=True)
        row = g.ctx.db.one("SELECT * FROM code_sessions")
        assert g.ctx.code._client(row)[3] == code_agent.MIN_CONTEXT
        text = "word " * 10000
        await g.say(text + "\n!say ok")
        assert text.strip() in mock_llm.requests[-1]["messages"][-1]["content"]        # nothing was cut for 8,192 tokens
    run(data_dir, scenario)


def test_the_helper_checks_the_model_before_each_call(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        real = g.backend.code

        async def code(slug, call_id, op, args, timeout):
            if op == "list":
                g.ctx.db.x("UPDATE providers SET context_tokens=16000")
            return await real(slug, call_id, op, args, timeout)
        g.backend.code = code
        got = await g.say(tool("explore", task=tool("list_files") + "!say found") + "!say ok")
        assert got["session"]["status"] == "error" and "16,000" in got["messages"][-1]["content"]
        assert len(mock_llm.requests) == 2
    run(data_dir, scenario)


def test_a_full_context_window_is_condensed(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        full, forced, real_ask, real_compact = [True], [], g.ctx.code._ask, code_agent.compact.compact

        async def ask(*args, **more):
            result = await real_ask(*args, **more)
            if full and full.pop():
                result.finish_reason = code_agent.FINISH_CONTEXT
            return result

        async def compact(*args, **more):
            forced.append(more["force"])
            return await real_compact(*args, **more)
        g.ctx.code._ask = ask
        code_agent.compact.compact = compact
        try:
            got = await g.say(tool("list_files") + "!say ok")
            assert forced == [True] and got["session"]["status"] == "idle"
            assert max(g.ctx.code._ratios.values()) > 1
            full.append(True)
            got = await g.say("!say cut")
            assert "context window" in got["messages"][-1]["content"] and "output limit" not in got["messages"][-1]["content"]
        finally:
            code_agent.compact.compact = real_compact
    run(data_dir, scenario)


# -- restart, old versions, routes -------------------------------------------------------------------------
def test_restart_in_the_middle(data_dir, mock_llm):
    async def main():
        g = await (await Grid(data_dir).start()).set_up(mock_llm)
        await g.session()
        await g.say(tool("run_command", command="git push"), ("waiting_approval",))
        await g.call("POST", g.one + "/messages", {"text": "and this"}, 202)
        db = g.ctx.db
        rows = {t: db.q("SELECT * FROM %s" % t) for t in ("code_sessions", "code_messages", "code_history", "approvals")}
        await g.close()
        raw = sqlite3.connect(Path(data_dir) / "grid.db")       # as if the process had been killed
        raw.execute("DELETE FROM code_history")
        for table, items in rows.items():
            for item in items:
                raw.execute("INSERT OR REPLACE INTO %s(%s) VALUES(%s)" % (table, ",".join(item), ",".join("?" * len(item))), tuple(item.values()))
        raw.commit()
        raw.close()
        again = await Grid(data_dir).start()
        again.url, again.sid, again.one = g.url, g.sid, g.one
        got = await again.call("GET", g.one)
        assert got["session"]["status"] == "idle" and "restarted" in got["messages"][-1]["content"]
        assert tools_of(got)[-1]["status"] == "cancelled"
        said = [m["content"] for m in code_store.history(again.ctx.db, g.sid) if m["role"] == "user"]
        assert said[-1] == "and this" and said.count("and this") == 1       # not lost for the model
        assert (await again.call("GET", "/api/approvals"))["approvals"] == []
        again.backend._tree(g.program["slug"])
        again.ctx.gridctl.backend.programs.setdefault(g.program["slug"], {"desktop": "active"})
        assert (await again.say("!say on"))["messages"][-1]["content"] == "on"
        await again.close()
    asyncio.run(asyncio.wait_for(main(), 60))


def test_a_command_is_in_the_audit_log_also_when_it_was_stopped_or_the_server_was_killed(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        real, at_work = g.backend.code, asyncio.Event()

        async def code(slug, call_id, op, args, timeout):
            if op == "exec":
                at_work.set()
                await asyncio.sleep(60)
            return await real(slug, call_id, op, args, timeout)

        async def logged():
            return [json.loads(e["detail"]) for e in (await g.call("GET", "/api/audit"))["entries"] if e["action"] == "code.run_command"]
        g.backend.code = code
        await g.say(tool("run_command", command="git push"), ("waiting_approval",))
        await g.answer(await g.card())
        await asyncio.wait_for(at_work.wait(), 10)
        assert await logged() == []
        g.ctx.code.start()                          # what a new start finds after the server was killed at this point
        want = {"session": g.sid, "what": "git push", "network": True}
        assert await logged() == [{**want, "interrupted": True}]
        g.ctx.code.start()
        assert len(await logged()) == 1             # only once
        code_agent_wait, code_agent.RESULT_WAIT_S = code_agent.RESULT_WAIT_S, 0.1
        try:
            await g.ctx.code._end(g.ctx.code.halt(g.program["id"]))
        finally:
            code_agent.RESULT_WAIT_S = code_agent_wait
        assert (await logged())[0] == want          # stopped: it may have run
    run(data_dir, scenario)


def test_what_an_older_version_leaves_behind(tmp_path):
    path = tmp_path / "grid.db"
    db = Database(path)
    for pid, slug in ((1, "a"), (2, "b"), (3, "c")):
        db.x("INSERT INTO programs(id, slug, name, created_at) VALUES(?,?,?,?)", (pid, slug, slug, "2027-01-01"))
        sid = db.x("INSERT INTO code_sessions(program_id, slug, program_created) VALUES(?,?,?)", (pid, slug, "2027-01-01"))
        db.x("INSERT INTO code_messages(session_id) VALUES(?)", (sid,))
        code_store.add_history(db, sid, {"role": "user"})
        code_store.note_changes(db, sid, [{"path": "x", "before": None, "after": "y", "existed": False, "exists": True}])
        code_store.set_rules(db, {"id": pid, "slug": slug, "created_at": "2027-01-01"}, [{"action": "read"}])
        code_store.set_setting(db, {"id": pid, "slug": slug, "created_at": "2027-01-01"}, heavy=1, later=["x"])
    db.x("DELETE FROM programs WHERE id=1")                                     # an older version deletes one,
    db.x("UPDATE programs SET slug='new', created_at='2027-02-02' WHERE id=2")     # and gives the id of another to a new one
    db.close()
    db = Database(path)
    assert [r["program_id"] for r in db.q("SELECT program_id FROM code_sessions")] == [3]
    assert [r["program_id"] for r in db.q("SELECT program_id FROM code_rules")] == [3]
    assert [code_store.heavy(db, n) for n in (1, 2, 3)] == [False, False, True] and code_store.later(db, 3) == ["x"]
    for table in ("code_messages", "code_history", "code_changes"):
        assert len(db.q("SELECT * FROM %s" % table)) == 1, table
    db.close()


def test_the_existing_tables_are_as_before(tmp_path):
    """A rollback puts an older version on this database: nothing it knows may have changed."""
    from cybertron.db import SCHEMA, SCHEMA_VERSION
    old = sqlite3.connect(":memory:")
    old.executescript(SCHEMA)
    new = Database(tmp_path / "x.db")
    assert "code_" not in SCHEMA and SCHEMA_VERSION == 1
    for (name,) in old.execute("SELECT name FROM sqlite_master WHERE type='table'"):
        columns = [r[1:] for r in old.execute("PRAGMA table_info(%s)" % name)]
        assert columns == [tuple(r.values())[1:] for r in new.q("PRAGMA table_info(%s)" % name)], name
    new.close()


def test_changes_are_against_the_start_of_the_session(tmp_path):
    db = Database(tmp_path / "x.db")
    note = lambda b, a: code_store.note_changes(db, 1, [{"path": "x", "before": b, "after": a, "existed": b is not None, "exists": a is not None}])  # noqa: E731
    note("1", "2")
    note("2", "3")
    row = db.one("SELECT * FROM code_changes")
    assert (row["old_text"], row["new_text"]) == ("1", "3")
    note("3", None)
    assert code_store.change_list(db, 1)[0]["status"] == "deleted"
    note(None, "1")
    assert code_store.change_list(db, 1) == []
    many = [{"path": str(n), "before": None, "after": "", "existed": False, "exists": True} for n in range(code_store.MAX_CHANGED_FILES + 3)]
    assert code_store.note_changes(db, 1, many) == 3
    db.close()


def test_routes_check_what_they_get(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        for folder in ("..", "/etc", "a/../../b", "~/../x", "~root"):
            await g.call("POST", g.url + "/sessions", {"folder": folder}, 400)
        await g.call("POST", g.url + "/sessions", {"mode": "fast"}, 400)
        await g.call("POST", g.one + "/messages", {"text": " "}, 400)
        await g.call("GET", g.one + "/diff?path=nope", expect=404)
        other = (await g.call("POST", "/api/programs", {"name": "Other", "role": "x"}, 201))["program"]
        foreign = "/api/programs/%d/code/sessions/%d" % (other["id"], g.sid)        # a session belongs to its program
        for method, path, body in (("GET", "", None), ("PUT", "", {"title": "x"}), ("DELETE", "", None), ("POST", "/messages", {"text": "x"}),
                                   ("POST", "/stop", {}), ("GET", "/diff?path=x", None)):
            await g.call(method, foreign + path, body, 404)
        await g.call("PUT", g.one, {"title": "New name"})
        assert (await g.call("GET", g.url))["sessions"][0]["title"] == "New name"
        got = await g.call("GET", g.url + "/file?path=README.txt")
        assert "simulated" in got["text"] and not got["binary"] and not got["truncated"]
        slug = g.program["slug"]
        g.backend.put(slug, g.backend.home(slug) + "/big", b"a" * (code_agent.VIEW_MAX + 5))
        g.backend.put(slug, g.backend.home(slug) + "/bin", b"\0\1")
        big = await g.call("GET", g.url + "/file?path=big")
        assert big["truncated"] and len(big["text"]) == code_agent.VIEW_MAX and big["size"] == code_agent.VIEW_MAX + 5
        assert (await g.call("GET", g.url + "/file?path=bin"))["binary"]
        await g.call("GET", g.url + "/file?path=nope", expect=404)
        await g.call("GET", g.url + "/file", expect=400)
        resp = await g.client.post(g.url + "/sessions", json={})                  # without the header that other sites cannot set
        assert resp.status == 403
    run(data_dir, scenario)


def test_desktop_that_is_off_and_an_older_programd(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm)
        await g.session()
        slug = g.program["slug"]
        g.backend.down.add(slug)
        got = await g.say("hi")
        assert got["session"]["status"] == "error" and "not running" in got["messages"][-1]["content"]
        g.backend.down.discard(slug)

        async def code(*args):
            from cybertron.programd_client import ProgramdError
            raise ProgramdError(404, "Not Found")
        g.backend.code = code
        got = await g.say("hi")
        assert got["session"]["status"] == "error" and "older version" in got["messages"][-1]["content"]
        assert mock_llm.requests == []
    run(data_dir, scenario)


def test_long_sessions_are_condensed(data_dir, mock_llm):
    async def scenario(g):
        await g.set_up(mock_llm, context=64001)
        await g.session()
        slug = g.program["slug"]
        g.backend.put(slug, g.backend.home(slug) + "/code/big.txt", ("word " * 300 + "\n").encode() * 10)
        got = await g.say("".join(tool("read_file", path="big.txt", offset=n) for n in range(1, 2)) * 60 + "!say end")
        assert got["session"]["status"] == "idle", got["messages"][-1]
        assert max(len(json.dumps(r["messages"])) for r in mock_llm.requests) < 64000 * 4
    run(data_dir, scenario)
