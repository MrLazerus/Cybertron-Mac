"""What the user can stop, hold and release, and what is left of the messages between programs after STOP,
RESET, the kill switch, a stopped desktop, a restart of the server and a delete (server/cybertron/
team_messages.py). How messages normally go: test_team_messages.py."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sqlite3
import sys
import unittest
from unittest import mock

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_mcp_runtime as real  # noqa: E402
import test_runtime_support as S  # noqa: E402
import test_team_messages as T  # noqa: E402
from test_team_messages import DONE, answer, call, calls, inbox, send  # noqa: E402

from cybertron import runtime as runtime_mod  # noqa: E402
from cybertron import team_messages, teams  # noqa: E402
from cybertron import team_policy as policy  # noqa: E402
from cybertron.app import create_app  # noqa: E402
from cybertron.gridctl import GridctlError  # noqa: E402


def reply_to(number, text="later", outcome="answered"):
    return call("team_reply", message_id=number, outcome=outcome, text=text)


class StopCase(T.TeamRunCase):
    async def working(self, name, script, chain=None):
        """Nova asks; ``name`` is then in the middle of working on it. Returns what lets it go on."""
        hold = asyncio.Event()
        self.plays[name] = [inbox(), {"content": "working", "hold": hold}, *script]
        before = len(self.seen.get(name, []))
        await self.tell("Nova", send(name.lower()), DONE, wait=False)
        await self.until(lambda: len(self.seen.get(name, [])) == before + 2)
        await self.until(lambda: self.runtime._states[self.ids["Nova"]].run_id is None)
        return hold

    async def restart(self, kill=False, before_start=None):
        """The server ends, and starts again on the same data."""
        await self.client.close()
        self.app = create_app(data_dir=self.tmp / "data", web_dir=self.tmp / "web", novnc_dir=self.tmp / "novnc", fake=True,
                              setup_token_file=self.tmp / "setup-token", auth_mode="password")
        self.ctx = self.app["ctx"]
        self.ctx.runtime.llm_backoff = 0.01
        self.db, self.msgs, self.runtime = self.ctx.db, self.ctx.team_messages, self.ctx.runtime
        if before_start is not None:
            before_start()
        self.client = TestClient(TestServer(self.app), cookie_jar=aiohttp.CookieJar(unsafe=True))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        await self.call("POST", "/api/login", {"password": "correct horse battery"})
        await self.desktops_up()

    async def desktops_up(self):
        """A simulated desktop is off after a restart of the simulation."""
        for program_id in self.ids.values():
            if self.ctx.programs.row(program_id) is not None:
                await self.post("/api/programs/%d/desktop" % program_id, {"action": "start"})

    async def release(self, name=None):
        out = await self.post("/api/teams/release", {"program_id": self.ids[name]} if name else {})
        await self.rest()
        return out["released"]

    def outcomes(self, name):
        """What the program has read about its requests, in any run: [(number, how it ended)]."""
        return sorted({(o["your_request"], o["ended_as"]) for body in self.seen.get(name, []) for text in T.results(body)
                       for o in (json.loads(line) for line in text.split("\n") if line.startswith('{"message_id"')) if o["kind"] == "outcome"})


class StopTests(StopCase):
    async def test_stop_on_one_of_several(self):
        await self.team("Nova", "Atlas", "Mara")
        hold = asyncio.Event()
        self.plays["Atlas"] = [inbox(), {"content": "working", "hold": hold}]
        self.plays["Mara"] = [inbox(), {"content": "working", "hold": hold}, reply_to(2, "from Mara"), DONE]
        self.plays["Nova"] = [calls(("team_send", dict(to="atlas", kind="question", subject="s", text="t")),
                                    ("team_send", dict(to="mara", kind="question", subject="s", text="t"))), DONE, inbox(), DONE, inbox(), DONE]
        await self.tell("Nova", wait=False)
        await self.until(lambda: all(len(self.seen.get(n, [])) == 2 for n in ("Atlas", "Mara")))
        await self.stop("Atlas")
        self.assertEqual((self.hold("Atlas"), self.hold("Mara"), self.hold("Nova")), ("stopped", None, None))
        self.assertEqual(self.states()[:2], [("question", "Nova", "Atlas", "stopped"), ("question", "Nova", "Mara", "opened")])
        self.assertIn("Stopped by the user.", self.chat("Atlas", "notice"))
        hold.set()
        await self.rest()
        self.assertEqual(self.states()[:2], [("question", "Nova", "Atlas", "stopped"), ("question", "Nova", "Mara", "answered")])
        self.assertEqual(self.outcomes("Nova"), [(1, "stopped")])
        self.assertIn("from Mara", json.dumps(self.seen["Nova"][-1]))
        self.assertEqual(self.states(kind="outcome"), [("outcome", None, "Nova", "opened")])
        self.assertEqual(self.chain(), ("done", None))
        self.assertEqual(self.rows()[0]["reason"], "stopped")

        # The next one waits, and the program says why, until the user releases it.
        self.plays["Nova"] = []             # Nova can have read the two results in one run
        await self.tell("Nova", send("atlas"), DONE)
        program = (await self.call("GET", "/api/programs/%d" % self.ids["Atlas"]))["program"]
        self.assertEqual((program["team_hold"], self.rows(kind="question")[-1]["state"]), ("stopped", "waiting"))
        self.assertEqual((await self.call("GET", "/api/state"))["teams"]["needs_you"], 1)
        # The user can work with it meanwhile; that does not release anything.
        await self.tell("Atlas")
        self.assertEqual((self.hold("Atlas"), self.rows(kind="question")[-1]["state"]), ("stopped", "waiting"))
        self.plays["Atlas"] = [inbox(), answer(), DONE]
        self.assertEqual(await self.release("Mara"), [])
        self.assertEqual(await self.release("Atlas"), [self.ids["Atlas"]])
        self.assertEqual(self.rows(kind="question")[-1]["state"], "answered")
        self.assertEqual([e["detail"] for e in await self.log_of("team.release")], [{"slug": "atlas", "was": "stopped"}])

    async def test_stop_in_the_run_that_sent_the_requests(self):
        """Then nobody is left to use the answers: everything that this run has set off ends."""
        await self.team("Nova", "Atlas", "Mara")
        hold, mine = asyncio.Event(), asyncio.Event()
        self.plays["Atlas"] = [inbox(), {"content": "working", "hold": hold}]
        self.plays["Nova"] = [send("atlas"), {"content": "more", "hold": mine}]
        await self.tell("Nova", wait=False)
        await self.until(lambda: len(self.seen.get("Atlas", [])) == 2)
        await self.stop("Nova")
        await self.rest()
        self.assertEqual(self.chain(), ("closed", "stopped"))
        self.assertEqual(self.states(), [("question", "Nova", "Atlas", "stopped")])         # and nobody is told
        self.assertEqual([r["outcome"] for r in self.runs()], ["stopped", "stopped"])
        self.assertEqual(self.chat("Atlas", "notice")[-1], "Stopped, because the messages between programs that this run belongs to were stopped.")
        self.assertEqual((self.hold("Nova"), self.hold("Atlas")), ("stopped", None))

    async def test_an_earlier_chain_goes_on(self):
        await self.team("Nova", "Atlas")
        hold = await self.working("Atlas", [reply_to(1), DONE])
        mine = asyncio.Event()
        await self.tell("Nova", {"content": "something else", "hold": mine}, wait=False)
        await self.until(lambda: self.status_of("Nova") == "working")
        await self.stop("Nova")
        self.assertEqual(self.chain(), ("open", None))
        hold.set()
        await self.rest()
        self.assertEqual(self.states(), [("question", "Nova", "Atlas", "answered"), ("reply", "Atlas", "Nova", "waiting")])
        self.plays["Nova"] = [inbox(), DONE]
        await self.release("Nova")
        self.assertEqual(self.states()[1][3], "opened")

    async def test_without_a_link_stop_is_what_it_was(self):
        await self.team("Nova", "Atlas")
        hold = asyncio.Event()
        await self.tell("Scout", {"content": "x", "hold": hold}, wait=False)
        await self.until(lambda: self.status_of("Scout") == "working")
        await self.stop("Scout")
        self.assertIsNone(self.hold("Scout"))
        await self.stop("Atlas")                # it does nothing at the moment, and the user still said stop
        self.assertEqual(self.hold("Atlas"), "stopped")

    async def test_a_message_that_waits_while_stop_is_pressed(self):
        """The end of a run lets the next message in. Not when the user has ended it."""
        await self.team("Nova", "Atlas", "Mara")
        hold = await self.working("Atlas", [])
        await self.act("Mara", "team_send", to="atlas", kind="question", subject="s", text="t")
        runs = len(self.runs(program_id=self.ids["Atlas"]))
        await self.stop("Atlas")
        await self.rest()
        self.msgs.tick()
        await self.rest()
        self.assertEqual(len(self.runs(program_id=self.ids["Atlas"])), runs)
        self.assertEqual(self.rows(from_id=self.ids["Mara"])[0]["state"], "waiting")
        hold.set()

    async def test_stop_a_chain(self):
        await self.team("Nova", "Atlas")
        hold = await self.working("Atlas", [])
        await self.act("Nova", "team_send", to="atlas", kind="question", subject="s", text="another chain")
        out = await self.post("/api/teams/chains/1/stop")
        self.assertEqual((out["state"], out["reason"], [m["state"] for m in out["messages"]]), ("closed", "user", ["stopped"]))
        self.plays["Atlas"] = [inbox(), answer(), DONE]
        await self.rest()
        self.assertIsNone(self.hold("Atlas"))           # the program itself may go on
        self.assertEqual(self.rows(chain_id=2, kind="question")[0]["state"], "answered")
        self.assertEqual(len(await self.log_of("team.chain_stop")), 1)
        await self.post("/api/teams/chains/1/stop")     # again: nothing to do
        self.assertEqual(len(await self.log_of("team.chain_stop")), 1)
        await self.post("/api/teams/chains/99/stop", expect=404)
        hold.set()

    async def test_an_own_run_cannot_go_on_in_a_stopped_chain(self):
        await self.team("Nova", "Atlas")
        self.quiet_server()
        run = team_messages.TeamRun(self.ids["Nova"], "own", "user")
        await self.in_run(run, "team_send", to="atlas", kind="question", subject="s", text="t")
        await self.post("/api/teams/chains/1/stop")
        out = await self.in_run(run, "team_send", to="atlas", kind="question", subject="s", text="t")
        self.assertIn("were stopped. Nothing more can be sent in this run.", out["text"])
        self.assertEqual(len(self.rows()), 1)


    async def test_stop_a_chain_in_which_only_a_note_is_left(self):
        await self.team("Nova", "Atlas")
        self.quiet_server()
        await self.act("Nova", "team_send", to="atlas", kind="note", subject="s", text="t")
        self.assertEqual(self.chain(), ("done", None))
        out = await self.post("/api/teams/chains/1/stop")
        self.assertEqual([m["state"] for m in out["messages"]], ["blocked"])
        self.assertIn("No message is waiting", (await self.act("Atlas", "team_inbox"))["text"])

    async def test_who_works_on_something_else_goes_on(self):
        """Atlas is stopped, who had asked Nova something that Nova has not even seen. Nova works on the
        answer of Mara, and has nothing to do with that."""
        await self.team("Nova", "Atlas", "Mara")
        go, block, mine = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self.plays["Mara"] = [inbox(), reply_to(2, "from Mara"), DONE]
        self.plays["Atlas"] = [inbox(), {**send("nova"), "hold": go}, {"content": "busy", "hold": block}]
        self.plays["Nova"] = [calls(("team_send", dict(to="atlas", kind="question", subject="s", text="t")),
                                    ("team_send", dict(to="mara", kind="question", subject="s", text="t"))), DONE,
                              inbox(), {"content": "I use the answer of Mara", "hold": mine}]
        await self.tell("Nova", wait=False)
        await self.until(lambda: len(self.seen.get("Nova", [])) == 4)
        go.set()
        await self.until(lambda: len(self.rows(kind="question")) == 3 and len(self.seen["Atlas"]) == 3)
        await self.stop("Atlas")
        await self.looked()
        self.assertFalse(self.runtime._states[self.ids["Nova"]].stop_requested)
        self.assertIsNone(self.runs(program_id=self.ids["Nova"], kind="wake")[0]["outcome"])
        mine.set(), block.set()
        await self.rest()
        self.assertEqual(self.runs(program_id=self.ids["Nova"], kind="wake")[0]["outcome"], "done")

    async def test_nobody_is_woken_for_work_that_was_called_off(self):
        """Nova asks Atlas, who asks Mara, who asks Atlas back. Atlas is stopped: nobody needs Mara any more."""
        await self.team("Nova", "Atlas", "Mara")
        hold = asyncio.Event()
        self.plays["Atlas"] = [inbox(), send("mara"), DONE, inbox(), {"content": "thinking", "hold": hold}]
        self.plays["Mara"] = [inbox(), send("atlas"), DONE]
        self.plays["Nova"] = [send("atlas"), DONE, inbox(), DONE]
        await self.tell("Nova", wait=False)
        await self.until(lambda: len(self.seen.get("Atlas", [])) == 5)
        await self.stop("Atlas")
        await self.rest()
        hold.set()
        self.assertEqual(len(self.runs(program_id=self.ids["Mara"])), 1)
        self.assertEqual(self.outcomes("Nova"), [(1, "stopped")])

    async def test_what_the_user_wrote_meanwhile_is_still_done(self):
        """The chain ends for a reason that has nothing to do with what the user has asked of Atlas."""
        for why in ("/api/programs/%d/reset", "/api/teams/chains/%d/stop"):
            with self.subTest(why=why):
                await self.team("Nova", "Atlas")
                hold = await self.working("Atlas", [])
                chain = self.rows()[-1]["chain_id"]
                await self.runtime.submit(self.ids["Atlas"], "WATER THE PLANTS", source="routine")
                seen = len(self.seen["Atlas"])
                await self.post(why % (self.ids["Nova"] if "programs" in why else chain))
                await self.rest()
                hold.set()
                self.assertEqual(self.chain(chain)[0], "closed")
                self.assertEqual(len(self.seen["Atlas"]), seen + 1)
                self.assertIn("WATER THE PLANTS", json.dumps(self.seen["Atlas"][-1]))
                await self.release()

    async def test_the_user_is_in_the_run(self):
        """It works for Nova, and the user has joined it. That Nova is reset is no reason to stop it; that the user
        stops the chain is one."""
        for why, outcome in (("/api/programs/%d/reset", "done"), ("/api/teams/chains/%d/stop", "stopped")):
            with self.subTest(why=why):
                await self.team("Nova", "Atlas")
                hold = await self.working("Atlas", [DONE])
                await self.post("/api/programs/%d/messages" % self.ids["Atlas"], {"text": "WATER THE PLANTS"})
                await self.post(why % (self.ids["Nova"] if "programs" in why else self.rows()[-1]["chain_id"]))
                hold.set()
                await self.rest()
                self.assertEqual(self.runs(program_id=self.ids["Atlas"])[-1]["outcome"], outcome)
                self.assertIn("WATER THE PLANTS", json.dumps(self.seen["Atlas"][-1]))       # otherwise in a run of its own
                await self.release()
                self.seen.clear()

    async def test_the_user_stops_a_chain_that_was_closed_before(self):
        """Nova was reset, and the run that the user has joined went on."""
        await self.team("Nova", "Atlas")
        hold = await self.working("Atlas", [DONE])
        await self.post("/api/programs/%d/messages" % self.ids["Atlas"], {"text": "WATER THE PLANTS"})
        await self.post("/api/programs/%d/reset" % self.ids["Nova"])
        self.assertEqual((self.chain(), self.status_of("Atlas")), (("closed", "reset"), "working"))
        for _ in range(2):
            out = await self.post("/api/teams/chains/1/stop")
            self.assertEqual((out["state"], out["reason"]), ("closed", "user"))
        hold.set()
        await self.rest()
        self.assertEqual(self.runs(program_id=self.ids["Atlas"])[-1]["outcome"], "stopped")
        self.assertEqual(len(await self.log_of("team.chain_stop")), 1)

    async def test_the_next_run_keeps_its_servers(self):
        """A run is called off, and its MCP servers are still being stopped when the next one begins."""
        await self.team("Nova", "Atlas")
        hold = await self.working("Atlas", [])
        stop_program, stopping, go, order = self.ctx.mcp.stop_program, asyncio.Event(), asyncio.Event(), []

        async def slow(program_id, slug=None):
            stopping.set()
            await go.wait()
            await stop_program(program_id, slug)
            order.append("stopped")

        def begins(body):
            order.append("the next run asks its model")
            return DONE
        self.plays["Atlas"] = [begins]
        await self.runtime.submit(self.ids["Atlas"], "WATER THE PLANTS", source="routine")
        state = self.runtime._states[self.ids["Atlas"]]
        before = state.run_id
        with mock.patch.object(self.ctx.mcp, "stop_program", slow):
            await self.post("/api/teams/chains/1/stop")
            await asyncio.wait_for(stopping.wait(), 5)
            await self.until(lambda: state.run_id not in (None, before))
            await asyncio.sleep(0.05)
            go.set()
            await self.rest()
        hold.set()
        self.assertEqual(order, ["stopped", "the next run asks its model"])
        self.assertIn("WATER THE PLANTS", json.dumps(self.seen["Atlas"][-1]))

    async def test_an_own_run_of_a_stopped_chain(self):
        """It cannot go on through another chain either, in which it has a request to answer."""
        await self.team("Nova", "Atlas", "Mara")
        self.quiet_server()
        await self.act("Mara", "team_send", to="nova", kind="question", subject="s", text="t")
        self.assertTrue(self.start("Nova"))
        await self.until(lambda: self.seen.get("Nova"))
        run = team_messages.TeamRun(self.ids["Nova"], "own", "user")
        await self.in_run(run, "team_send", to="atlas", kind="question", subject="s", text="t")
        await self.post("/api/teams/chains/2/stop")
        for tool, args in (("team_reply", dict(message_id=1, outcome="answered", text="x")), ("team_send", dict(to="mara", kind="note", subject="s", text="t"))):
            self.assertFalse((await self.in_run(run, tool, **args))["ok"], tool)
        self.assertEqual(len(self.rows()), 2)

    async def test_stop_while_the_desktop_goes_down(self):
        """The user has pressed both. STOP says that nothing goes on by itself."""
        await self.team("Nova", "Atlas")
        hold = await self.working("Atlas", [])
        asked, go = asyncio.Event(), asyncio.Event()
        run = self.ctx.gridctl.run

        async def slow(cmd, *args, **more):
            if cmd == "desktop-stop":
                asked.set()
                await go.wait()
            return await run(cmd, *args, **more)
        with mock.patch.object(self.ctx.gridctl, "run", slow):
            job = asyncio.ensure_future(self.post("/api/programs/%d/desktop" % self.ids["Atlas"], {"action": "stop"}))
            await asked.wait()
            await self.stop("Atlas")
            go.set()
            await job
        hold.set()
        await self.rest()
        self.assertEqual((self.hold("Atlas"), self.rows()[0]["state"]), ("stopped", "waiting"))
        await self.post("/api/programs/%d/desktop" % self.ids["Atlas"], {"action": "start"})
        await self.rest()
        self.assertEqual(len(self.runs(program_id=self.ids["Atlas"])), 1)           # it waits until the user releases it


class ResetTests(StopCase):
    """The program forgets what it was working on, so nothing half done goes on."""
    async def reset(self, name):
        await self.post("/api/programs/%d/reset" % self.ids[name])

    async def test_a_request_it_was_working_on(self):
        await self.team("Nova", "Atlas", "Mara")
        hold = await self.working("Atlas", [])
        await self.act("Mara", "team_send", to="atlas", kind="question", subject="s", text="not opened yet")
        await self.act("Mara", "team_send", to="atlas", kind="note", subject="s", text="a note")
        exposure = self.exposure("Atlas")
        self.plays["Nova"] = [inbox(), DONE]
        await self.reset("Atlas")
        await self.rest()
        hold.set()
        self.assertEqual(self.states()[0], ("question", "Nova", "Atlas", "stopped"))
        self.assertEqual(self.outcomes("Nova"), [(1, "stopped")])
        self.assertEqual(self.hold("Atlas"), "stopped")
        self.assertEqual(S.history(self.db, self.ids["Atlas"]), [])
        # What it had not opened waits, and comes once the user releases it.
        self.assertEqual([m["state"] for m in self.rows(from_id=self.ids["Mara"])], ["waiting", "waiting"])
        self.assertEqual((self.exposure("Atlas"), exposure), (["Nova"], ["Nova"]))
        self.plays["Atlas"] = [inbox(), answer(), DONE]
        await self.release("Atlas")
        self.assertEqual(self.rows(from_id=self.ids["Mara"])[0]["state"], "answered")

    async def test_the_program_that_started_the_chain(self):
        await self.team("Nova", "Atlas")
        hold = await self.working("Atlas", [])
        await self.reset("Nova")
        await self.rest()
        hold.set()
        self.assertEqual((self.chain(), self.states()), (("closed", "reset"), [("question", "Nova", "Atlas", "stopped")]))
        self.assertEqual((self.hold("Nova"), self.hold("Atlas")), ("stopped", None))

    async def test_a_reply_that_waits_or_is_expected(self):
        """Nova has asked Atlas, who asked Mara and Iris. Atlas is reset when one of the answers waits for it."""
        await self.team("Nova", "Atlas", "Mara", "Iris")
        hold, block = asyncio.Event(), asyncio.Event()
        self.plays["Mara"] = [inbox(), reply_to(2, "quick"), DONE]
        self.plays["Iris"] = [inbox(), {"content": "slow", "hold": hold}]
        self.plays["Atlas"] = [inbox(), calls(("team_send", dict(to="mara", kind="question", subject="s", text="t")),
                                              ("team_send", dict(to="iris", kind="question", subject="s", text="t"))), {"content": "busy", "hold": block}]
        self.plays["Nova"] = [send("atlas"), DONE, inbox(), DONE]
        await self.tell("Nova", wait=False)
        await self.until(lambda: self.rows(kind="reply") and len(self.seen.get("Iris", [])) == 2)
        runs = len(self.runs(program_id=self.ids["Atlas"]))
        await self.reset("Atlas")
        await self.rest()
        self.assertEqual(self.states()[:4], [("question", "Nova", "Atlas", "stopped"), ("question", "Atlas", "Mara", "answered"),
                                             ("question", "Atlas", "Iris", "cancelled"), ("reply", "Mara", "Atlas", "blocked")])
        self.assertEqual(self.rows(kind="outcome", to_id=self.ids["Atlas"]), [])
        await self.release()
        self.assertEqual(len(self.runs(program_id=self.ids["Atlas"])), runs)
        self.assertEqual((self.outcomes("Nova"), self.chain()), ([(1, "stopped")], ("done", None)))
        hold.set(), block.set()

    async def test_what_it_has_read_before(self):
        await self.team("Nova", "Atlas", "Iris")
        self.quiet_server()
        await self.act("Nova", "team_send", to="atlas", kind="note", subject="s", text="REMEMBER")
        await self.act("Atlas", "team_inbox")
        await self.change(self.cut("Nova", "Iris"))
        await self.reset("Atlas")
        self.assertEqual(self.states(), [("note", "Nova", "Atlas", "opened")])              # does not come again
        self.assertEqual((await self.act("Atlas", "team_inbox"))["text"], "No message is waiting for you in this run.")
        self.assertFalse((await self.act("Atlas", "team_send", to="iris", kind="note", subject="s", text="t"))["ok"])
        await self.tell("Atlas", call("memory_write", content="a"), call("team_inbox", message_id=1), call("memory_write", content="b"), DONE)
        self.assertEqual([s for _, s, _ in self.tools_of("Atlas")], ["ok", "ok", "error"])      # by its number, and with the protections

    async def test_the_server_ends_between_the_hold_and_the_reset(self):
        await self.team("Nova", "Atlas")
        hold = await self.working("Atlas", [])
        with mock.patch.object(self.runtime, "_stop", side_effect=asyncio.CancelledError()):
            with self.assertRaises(asyncio.CancelledError):
                await self.runtime.reset(self.ids["Atlas"])
        self.assertEqual((self.hold("Atlas"), self.rows()[0]["state"]), ("stopped", "stopped"))
        hold.set()
        await self.restart()
        await self.rest()
        self.assertEqual((self.hold("Atlas"), self.rows()[0]["state"]), ("stopped", "stopped"))


class KillTests(StopCase):
    async def kill(self, on=True):
        await self.post("/api/kill", {"on": on})

    async def test_everything_is_closed_for_good(self):
        await self.team("Nova", "Atlas", "Mara")
        hold = await self.working("Atlas", [])
        await self.act("Mara", "team_send", to="atlas", kind="question", subject="s", text="t")
        await self.act("Mara", "team_send", to="atlas", kind="note", subject="s", text="t")
        await self.kill()
        self.assertEqual([self.chain(n) for n in (1, 2, 3)], [("closed", "kill"), ("closed", "kill"), ("done", None)])
        self.assertEqual([m["state"] for m in self.rows()], ["stopped", "stopped", "blocked"])       # the note, too
        out = await self.act("Nova", "team_send", to="atlas", kind="note", subject="s", text="t")
        self.assertEqual(out["text"], "The kill switch is on. Nothing can be sent.")
        runs = len(self.runs(kind="wake"))
        await self.kill(False)
        self.msgs.tick()
        await self.rest()
        self.assertEqual(len(self.runs(kind="wake")), runs)         # nothing resumes
        self.assertEqual(self.rows(kind="outcome"), [])
        self.assertEqual(self.chat("Atlas", "notice")[-1], "Stopped by the user.")
        hold.set()

    async def test_kill_during_a_delivery(self):
        """The one moment in which something is waited for."""
        await self.team("Nova", "Atlas")
        self.quiet_server()
        await self.act("Nova", "team_send", to="atlas", kind="question", subject="s", text="t")
        asked, go = asyncio.Event(), asyncio.Event()

        async def slow(program_id, running=False):
            asked.set()
            await go.wait()
            return True
        with mock.patch.object(self.ctx.programs, "access_is_known", slow):
            self.deliver()
            await asyncio.wait_for(asked.wait(), 5)
            await self.kill()
            go.set()
            await self.rest()
            await self.kill(False)
            await self.rest()
        self.assertEqual((self.rows()[0]["state"], self.runs(kind="wake"), self.seen.get("Atlas")), ("stopped", [], None))

    async def test_kill_during_a_send(self):
        await self.team("Nova", "Atlas")

        def pulled(body):
            self.db.set_setting("kill", "1")            # as far as set_kill gets before the run has noticed
            return send("atlas")
        await self.tell("Nova", pulled, DONE)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.tools_of("Nova")[0][1:], ("error", "The kill switch is on. Nothing can be sent."))
        # And the switch itself, while the model is about to ask for a message.
        await self.kill(False)
        hold = asyncio.Event()
        await self.tell("Nova", {**send("atlas"), "hold": hold}, DONE, wait=False)
        await self.until(lambda: len(self.seen["Nova"]) == 3)
        job = asyncio.ensure_future(self.kill())
        hold.set()
        await job
        await self.kill(False)
        await self.rest()
        self.assertEqual([m["state"] for m in self.rows() if m["state"] != "stopped"], [])
        self.assertNotIn("Atlas", self.seen)

    async def test_a_note_by_itself(self):
        """A note needs no run, so its chain is done as soon as it is sent. It still ends with everything else."""
        await self.team("Nova", "Atlas")
        self.quiet_server()
        await self.act("Nova", "team_send", to="atlas", kind="note", subject="s", text="alone")
        await self.kill()
        self.assertEqual(self.rows()[0]["state"], "blocked")
        await self.kill(False)
        self.assertIn("No message is waiting", (await self.act("Atlas", "team_inbox"))["text"])

    async def test_a_fault_when_it_was_switched_on(self):
        """Then it is done when the user releases the kill switch, before anything can start."""
        await self.team("Nova", "Atlas")
        self.quiet_server()
        await self.act("Nova", "team_send", to="atlas", kind="question", subject="s", text="t")
        with mock.patch.object(self.msgs, "kill", side_effect=RuntimeError("broken")), self.assertLogs("cybertron.runtime", "ERROR"):
            await self.kill()
        self.assertEqual(self.rows()[0]["state"], "waiting")
        await self.kill(False)
        self.deliver()
        await self.rest()
        self.assertEqual((self.rows()[0]["state"], self.chain(), self.seen), ("stopped", ("closed", "kill"), {}))

    async def test_a_fault_that_lasts(self):
        """The kill switch can be released all the same. The programs work, and their messages do not."""
        await self.team("Nova", "Atlas")
        self.quiet_server()
        await self.act("Nova", "team_send", to="atlas", kind="question", subject="s", text="t")
        with mock.patch.object(self.msgs, "kill", side_effect=RuntimeError("broken")), self.assertLogs("cybertron", "ERROR"):
            await self.kill()
            await self.kill(False)
            self.assertFalse((await self.call("GET", "/api/state"))["kill"])
            out = await self.call("GET", "/api/teams")
            self.assertEqual((out["needs_you"], "could not be put in order" in out["problem"]), (1, True))
            self.assertEqual((await self.act("Nova", "team_send", to="atlas", kind="note", subject="s", text="t"))["text"], team_messages.NOT_IN_ORDER)
            await self.tell("Atlas", text="hello")
            self.msgs.poke()
            await self.rest()
            with self.assertRaises(RuntimeError):
                self.msgs.tick()                # tries again, and it still does not work
        self.assertEqual((len(self.seen["Atlas"]), self.rows()[0]["state"]), (1, "waiting"))
        self.msgs.tick()
        await self.rest()
        self.assertEqual((self.rows()[0]["state"], self.chain(), len(self.seen["Atlas"])), ("stopped", ("closed", "kill"), 1))
        out = await self.call("GET", "/api/teams")
        self.assertEqual((out["needs_you"], out["problem"]), (0, None))
        self.assertTrue((await self.act("Nova", "team_send", to="atlas", kind="note", subject="s", text="t"))["ok"])

    async def test_a_fault_in_here_does_not_keep_kill_from_working(self):
        await self.team("Nova", "Atlas")
        hold = await self.working("Atlas", [])
        with mock.patch.object(self.msgs, "kill", side_effect=RuntimeError("broken")), self.assertLogs("cybertron.runtime", "ERROR"):
            await self.kill()
        self.assertEqual(self.db.get_setting("kill"), "1")
        await self.rest()
        self.assertEqual(self.status_of("Atlas"), "idle")
        for name in ("user_stop", "user_reset", "end"):
            with mock.patch.object(self.msgs, name, side_effect=RuntimeError("broken")), self.assertLogs("cybertron.runtime", "ERROR"):
                await self.kill(False)
                await self.tell("Scout", {"content": "x", "hold": hold}, wait=False)
                await self.until(lambda: self.status_of("Scout") == "working")
                await self.post("/api/programs/%d/%s" % (self.ids["Scout"], "reset" if name == "user_reset" else "stop"))
                self.assertEqual(self.status_of("Scout"), "idle")
        hold.set()


class SwitchTests(StopCase):
    async def test_messaging_off_and_on(self):
        await self.team("Nova", "Atlas", "Mara")
        hold = await self.working("Atlas", [reply_to(1, "finished"), DONE])
        await self.act("Mara", "team_send", to="atlas", kind="question", subject="s", text="t")
        await self.call("PUT", "/api/teams/settings", {"enabled": False})
        self.plays["Nova"] = [inbox(), DONE]
        hold.set()
        await self.rest()
        # Finished work is not lost, and everything waits.
        self.assertEqual([(m["kind"], m["state"]) for m in self.rows()], [("question", "answered"), ("question", "waiting"), ("reply", "waiting")])
        self.assertEqual(self.chain(), ("open", None))
        out = await self.act("Nova", "team_send", to="atlas", kind="note", subject="s", text="t")
        self.assertEqual(out["text"], "Messages between programs are switched off at the moment.")
        self.assertEqual((await self.act("Nova", "team_inbox"))["text"], "Messages between programs are switched off at the moment.")
        self.plays["Atlas"] = [inbox(), answer(), DONE]
        await self.on()
        await self.rest()
        self.assertEqual([m["state"] for m in self.rows()][:3], ["answered", "answered", "opened"])

    async def test_a_rule_that_cannot_be_read_stops_everything(self):
        await self.team("Nova", "Atlas")
        self.quiet_server()
        await self.act("Nova", "team_send", to="atlas", kind="question", subject="s", text="t")
        bad = self.db.x("INSERT INTO team_rules(effect, from_kind, from_id, to_kind, to_id, kinds) VALUES('allow','program',1,'program',2,'[\"teleport\"]')")
        self.deliver()
        await self.rest()
        self.assertEqual(self.states(), [("question", "Nova", "Atlas", "waiting")])
        self.assertFalse((await self.act("Nova", "team_send", to="atlas", kind="note", subject="s", text="t"))["ok"])
        self.plays["Atlas"] = [inbox(), answer(), DONE]
        await self.change({"op": "rule.delete", "id": bad})
        await self.rest()
        self.assertEqual(self.states()[0][3], "answered")

    async def test_a_stopped_desktop(self):
        """Its run ends, as it does today. What it was doing for others goes on once the desktop is back."""
        await self.team("Nova", "Atlas")
        hold = await self.working("Atlas", [])
        desktop = "/api/programs/%d/desktop" % self.ids["Atlas"]
        await self.post(desktop, {"action": "stop"})
        await self.rest()
        hold.set()
        self.assertEqual((self.states(), self.hold("Atlas")), ([("question", "Nova", "Atlas", "waiting")], None))
        self.assertEqual(self.runs(program_id=self.ids["Atlas"])[0]["outcome"], "interrupted")
        self.msgs.tick()
        await self.rest()
        self.assertEqual(len(self.runs(program_id=self.ids["Atlas"])), 1)
        self.plays["Atlas"] = [inbox(), answer(), DONE]
        await self.post(desktop, {"action": "start"})
        await self.until(lambda: self.states()[0][3] == "answered", 20)
        await self.rest()
        self.assertIn("An earlier run that worked on message 1 was interrupted", json.dumps(self.seen["Atlas"][-1]))
        # A restart of it during the work does not end the run.
        hold = await self.working("Atlas", [])
        self.plays["Nova"] = []
        self.plays["Atlas"] += [inbox(), answer(), DONE]
        await self.post(desktop, {"action": "restart"})
        hold.set()
        await self.until(lambda: self.rows(kind="question")[-1]["state"] == "answered", 20)
        await self.rest()
        self.assertEqual((self.hold("Atlas"), [r["outcome"] for r in self.runs(program_id=self.ids["Atlas"])]), (None, ["interrupted", "done", "done"]))
        # If the desktop cannot be stopped, the mark does not stay.
        with mock.patch.object(self.ctx.programs, "_desktop_action", side_effect=RuntimeError("no")):
            with self.assertRaises(RuntimeError):
                await self.ctx.programs.desktop_action(self.ids["Atlas"], "stop")
        self.assertEqual(self.msgs._desktop_off, {})


class RestartTests(StopCase):
    async def test_in_the_middle_of_a_run(self):
        """Nothing that another program asked for starts by itself after a restart."""
        await self.team("Nova", "Atlas", "Mara")
        hold = await self.working("Atlas", [])
        await self.act("Mara", "team_send", to="atlas", kind="note", subject="s", text="only a note")
        text = "How many?"
        self.assertIn(text, json.dumps(S.history(self.db, self.ids["Atlas"])))
        await self.restart()
        await self.rest()
        hold.set()
        self.assertEqual(self.states()[0], ("question", "Nova", "Atlas", "waiting"))
        self.assertEqual((self.hold("Atlas"), self.hold("Nova"), self.hold("Mara")), ("restart", None, None))
        self.assertEqual(self.runs(program_id=self.ids["Atlas"])[0]["outcome"], "interrupted")
        self.assertEqual(self.rows(kind="outcome"), [])
        # Its text is not in the transcript any more, so that no later run and no older version sends it again.
        self.assertNotIn(text, json.dumps(S.history(self.db, self.ids["Atlas"])))
        self.assertIn("Message 1 from Nova. Message 1 is still open. Read it again with team_inbox.", json.dumps(S.history(self.db, self.ids["Atlas"])))
        self.assertEqual((await self.call("GET", "/api/teams"))["held"], [{"program_id": self.ids["Atlas"], "reason": "restart"}])
        seen = len(self.seen["Atlas"])
        self.plays["Atlas"], self.plays["Nova"] = [inbox(), answer(), DONE], [inbox(), DONE]
        self.assertEqual(await self.release(), [self.ids["Atlas"]])
        self.assertEqual([m["state"] for m in self.rows(chain_id=1)], ["answered", "opened"])
        self.assertIn("An earlier run that worked on message 1 was interrupted and may have done part of the work: check before you do anything twice.",
                      self.seen["Atlas"][seen]["messages"][-1]["content"])

    async def test_a_reply_that_waited(self):
        await self.team("Nova", "Atlas")
        self.plays["Atlas"] = [inbox(), answer("the answer"), DONE]
        await self.tell("Nova", send("atlas"), DONE, wait=False)
        await self.until(lambda: self.rows(kind="reply"))
        self.quiet_server()
        self.db.x("UPDATE team_messages SET state='waiting', opened_at=NULL WHERE kind='reply'")
        await self.restart()
        self.assertEqual((self.hold("Nova"), self.hold("Atlas")), ("restart", None))
        self.plays["Nova"] = [inbox(), DONE]
        await self.release("Nova")
        self.assertEqual(self.states(kind="reply")[0][3], "opened")

    async def test_a_request_that_expires_while_nobody_is_there(self):
        """After a restart nothing starts by itself. That it has expired is no exception."""
        old = "UPDATE team_messages SET created_at='2026-12-20T00:00:00.000Z'"
        for meanwhile in (True, False):
            with self.subTest(while_the_server_was_off=meanwhile):
                self.seen.clear()
                await self.team("Nova", "Atlas")
                self.quiet_server()
                await self.act("Nova", "team_send", to="atlas", kind="question", subject="s", text="t")
                self.plays["Nova"] = [inbox(), DONE]
                await self.restart(before_start=(lambda: self.db.x(old)) if meanwhile else None)
                if not meanwhile:
                    self.db.x(old)
                    self.msgs.tick()
                await self.rest()
                self.assertEqual((self.rows(kind="question")[-1]["state"], self.hold("Nova"), self.seen), ("expired", "restart", {}))
                await self.release()
                self.assertEqual(self.rows(kind="outcome")[-1]["state"], "opened")

    async def test_whose_text_it_has_read_is_still_known(self):
        await self.team("Atlas", "Mara", "Iris")
        await self.act("Atlas", "team_send", to="mara", kind="note", subject="s", text="t")
        await self.act("Mara", "team_inbox")
        await self.change(self.cut("Atlas", "Iris"))
        await self.restart()
        self.assertEqual(self.exposure("Mara"), ["Atlas"])
        out = await self.act("Mara", "team_send", to="iris", kind="note", subject="s", text="t")
        self.assertIn("may carry text from a program", out["text"])

    async def test_a_run_whose_end_was_not_recorded(self):
        """It would take up one of the three places for ever, and its request would never end."""
        await self.team("Nova", "Atlas")
        hold = await self.working("Atlas", [DONE])
        with mock.patch.object(self.msgs, "_end_run", side_effect=RuntimeError("once")), self.assertLogs("cybertron.runtime", "ERROR"):
            hold.set()
            await self.rest()
        self.assertEqual(self.msgs._usage()["active"], 1)
        self.plays["Atlas"] = [inbox(), answer(), DONE]
        with self.assertLogs("cybertron", "ERROR"):
            self.msgs.tick()
        await self.rest()
        self.assertEqual((self.msgs._usage()["active"], self.rows()[0]["state"]), (0, "answered"))
        self.assertEqual([r["outcome"] for r in self.runs(program_id=self.ids["Atlas"])], ["error", "done"])

    async def test_a_restart_while_kill_is_on(self):
        await self.team("Nova", "Atlas")
        self.quiet_server()
        await self.act("Nova", "team_send", to="atlas", kind="question", subject="s", text="t")
        await self.restart(before_start=lambda: self.db.set_setting("kill", "1"))
        self.assertEqual((self.chain(), self.rows()[0]["state"], self.hold("Atlas")), (("closed", "kill"), "stopped", None))

    async def test_when_it_cannot_be_put_in_order(self):
        await self.team("Nova", "Atlas")
        self.quiet_server()
        await self.act("Nova", "team_send", to="atlas", kind="question", subject="s", text="t")

        def break_it():
            self.msgs.put_away_results = mock.Mock(side_effect=sqlite3.OperationalError("database or disk is full"))
        with self.assertLogs("cybertron.app", "ERROR"):
            await self.restart(before_start=break_it)
        self.msgs.poke()
        await self.tell("Scout")                        # everything else works
        # Nothing is accepted that nobody would deliver, and the user is told.
        await self.tell("Nova", send("atlas", "note"), DONE)
        self.assertEqual(self.tools_of("Nova")[-1][1:], ("error", team_messages.NOT_IN_ORDER))
        self.assertEqual((self.states(), len(self.runs())), ([("question", "Nova", "Atlas", "waiting")], 1))
        self.assertNotIn("Atlas", self.seen)
        out = await self.call("GET", "/api/teams")
        self.assertIn("could not be put in order", out["problem"])
        self.assertEqual(((await self.call("GET", "/api/state"))["teams"]["needs_you"], out["needs_you"]), (2, 2))      # with the hold
        # It is tried again every 30 seconds.
        del self.msgs.put_away_results
        self.plays["Atlas"] = [inbox(), answer(), DONE]
        self.msgs.tick()
        await self.rest()
        self.assertEqual((self.hold("Atlas"), (await self.call("GET", "/api/teams"))["problem"]), ("restart", None))
        await self.release()
        self.assertEqual(self.rows()[0]["state"], "answered")


    async def test_no_run_starts_while_it_is_not_in_order(self):
        """The delivery waits for the VM. Meanwhile the kill switch goes on and off, and closing the chains fails twice."""
        await self.team("Nova", "Atlas")
        self.quiet_server()
        asked, go, known = asyncio.Event(), asyncio.Event(), self.ctx.programs.access_is_known

        async def slow(program_id, running=False):
            if running and program_id == self.ids["Atlas"]:
                asked.set()
                await go.wait()
            return await known(program_id, running=running)
        with mock.patch.object(self.ctx.programs, "access_is_known", slow):
            await self.act("Nova", "team_send", to="atlas", kind="question", subject="s", text="t")
            self.plays["Atlas"] = [inbox(), DONE]
            self.deliver()
            await asyncio.wait_for(asked.wait(), 5)
            with mock.patch.object(self.msgs, "kill", side_effect=sqlite3.OperationalError("disk I/O error")), self.assertLogs("cybertron", "ERROR"):
                for on in (True, False):
                    await self.post("/api/kill", {"on": on})
                self.assertFalse(self.msgs.in_order)
                go.set()
                await self.until(lambda: self.msgs._pumping is None or self.msgs._pumping.done())
        self.assertEqual((self.runs(kind="wake"), self.seen.get("Atlas")), ([], None))
        self.msgs.tick()
        self.assertEqual((self.msgs.in_order, self.rows()[0]["state"]), (True, "stopped"))


class DeleteTests(StopCase):
    async def delete(self, name, expect=200):
        return await self.call("DELETE", "/api/programs/%d" % self.ids[name], expect=expect)

    async def test_with_open_messages(self):
        await self.team("Nova", "Atlas", "Mara", "Iris")
        self.quiet_server()
        for one, two, kind in (("Nova", "atlas", "question"), ("Atlas", "nova", "question"), ("Atlas", "nova", "note"), ("Atlas", "mara", "note"), ("Mara", "atlas", "note")):
            await self.act(one, "team_send", to=two, kind=kind, subject="s", text="t")
        await self.act("Mara", "team_inbox")
        await self.act("Mara", "team_send", to="nova", kind="note", subject="s", text="carries something of Atlas")
        await self.change(self.cut("Atlas", "Iris"))
        await self.act("Mara", "team_send", to="iris", kind="note", subject="s", text="t")
        entry = next(c for c in (await self.call("GET", "/api/teams"))["confirmations"]["open"] if c["type"] == "pass")
        await self.post("/api/teams/reach", {"passes": [{k: entry[k] for k in ("program_ids", "carrier_id", "fingerprint")}]})
        atlas = self.ids["Atlas"]
        await self.delete("Atlas")
        self.assertEqual([(m["kind"], m["from_name"], m["to_name"], m["state"], m["reason"]) for m in self.rows()][:5], [
            ("question", "Nova", "Atlas", "cancelled", "deleted"), ("question", "Atlas", "Nova", "stopped", "deleted"),
            ("note", "Atlas", "Nova", "blocked", "deleted"), ("note", "Atlas", "Mara", "opened", None), ("note", "Mara", "Atlas", "blocked", "deleted")])
        self.assertEqual(self.states(kind="outcome"), [("outcome", None, "Nova", "waiting")])           # only for what Nova asked
        # Its id is nowhere any more, and the next program with it inherits nothing.
        for table, columns in (("team_messages", "from_id to_id"), ("team_chains", "program_id"), ("team_runs", "program_id charged_to"),
                               ("team_exposure", "program_id origin_id"), ("team_passes", "low_id high_id carrier_id"), ("team_links", "low_id high_id"),
                               ("team_known", "program_id"), ("team_programs", "program_id"), ("team_rules", "from_id to_id")):
            for column in columns.split():
                self.assertEqual(self.db.q(f"SELECT * FROM {table} WHERE {column}=?", (atlas,)), [], (table, column))
        self.assertFalse([m for m in self.rows() if atlas in json.loads(m["via"])])
        self.db.x("INSERT INTO programs(id, name, slug, created_at) VALUES(?, 'Other', 'other', '2027-01-01T00:00:00.000Z')", (atlas,))
        teams.add_program(self.db, atlas, "other", "2027-01-01T00:00:00.000Z")
        self.ids["Other"] = atlas
        del self.ids["Atlas"]
        await self.restart()
        self.assertEqual((self.exposure("Other"), self.hold("Other")), ([], None))
        self.assertEqual(self.rows(to_id=atlas) + self.rows(from_id=atlas), [])
        found = await self.call("GET", "/api/teams/messages?program=atlas&limit=100")
        self.assertEqual(len(found["messages"]), 5)                 # the log keeps the name it had
        self.assertEqual({m["from"]["id"] for m in found["messages"] if m["from"]["name"] == "Atlas"}, {None})
        self.plays["Nova"] = [inbox(), DONE]
        await self.release("Nova")
        self.assertEqual(self.outcomes("Nova"), [(1, "cancelled")])
        self.assertNotIn("carries", json.dumps(self.seen["Nova"]))

    async def test_while_it_works(self):
        await self.team("Nova", "Atlas")
        hold = await self.working("Atlas", [])
        self.plays["Nova"] = [inbox(), DONE]
        await self.delete("Atlas")
        await self.rest()
        hold.set()
        self.assertEqual(self.outcomes("Nova"), [(1, "stopped")])
        self.assertEqual(self.chain(), ("done", None))

    async def test_the_one_who_asked(self):
        await self.team("Nova", "Atlas")
        hold = await self.working("Atlas", [])
        await self.delete("Nova")
        await self.rest()
        hold.set()
        self.assertEqual((self.chain(), self.rows()[0]["state"]), (("closed", "deleted"), "stopped"))
        self.assertEqual(self.runs(kind="wake")[0]["outcome"], "stopped")

    async def test_a_delete_that_fails(self):
        """Its conversation is gone by then, so it is treated as after a RESET. And it gets nothing meanwhile."""
        await self.team("Nova", "Atlas", "Mara")
        hold = await self.working("Atlas", [])
        waiting = {}

        run = self.ctx.gridctl.run

        async def refuse(cmd, *args, **more):
            if cmd != "program-delete":
                return await run(cmd, *args, **more)
            await self.act("Mara", "team_send", to="atlas", kind="question", subject="s", text="meanwhile")
            waiting["blocked"] = self.msgs._not_now(self.ids["Atlas"])
            raise GridctlError("no", 502)
        with mock.patch.object(self.ctx.gridctl, "run", refuse):
            await self.delete("Atlas", expect=502)
        await self.rest()
        hold.set()
        self.assertEqual(waiting, {"blocked": "no such program"})
        self.assertEqual((self.hold("Atlas"), self.msgs._leaving), ("stopped", set()))
        self.assertEqual([m["state"] for m in self.rows(kind="question")], ["stopped", "waiting"])
        self.plays["Atlas"] = [inbox(), answer(), DONE]
        await self.desktops_up()
        await self.release("Atlas")
        self.assertEqual([m["state"] for m in self.rows(kind="question")], ["stopped", "answered"])


    async def test_a_delete_that_fails_while_it_reads_an_answer(self):
        await self.team("Nova", "Atlas", "Mara")
        hold = asyncio.Event()
        self.plays["Mara"] = [inbox(), reply_to(2, "from Mara"), DONE]
        self.plays["Atlas"] = [inbox(), send("mara"), DONE, inbox(), {"content": "x", "hold": hold}]
        await self.tell("Nova", send("atlas"), DONE, wait=False)
        await self.until(lambda: len(self.seen.get("Atlas", [])) == 5)
        run = self.ctx.gridctl.run

        async def refuse(cmd, *args, **more):
            if cmd == "program-delete":
                raise GridctlError("no")
            return await run(cmd, *args, **more)
        with mock.patch.object(self.ctx.gridctl, "run", refuse):
            await self.delete("Atlas", expect=502)
        hold.set()
        await self.rest()
        runs = len(self.runs(program_id=self.ids["Atlas"]))
        await self.desktops_up()
        await self.release("Atlas")
        self.assertEqual(len(self.runs(program_id=self.ids["Atlas"])), runs)        # it does not know any more what it was about
        self.assertEqual(self.rows()[0]["state"], "stopped")

    async def test_an_older_version_deletes_the_one_who_started_it(self):
        """It knows nothing of teams. The chain is closed at the next start, and nothing waits in it for ever."""
        await self.team("Nova", "Atlas", "Mara")
        hold = asyncio.Event()
        self.plays["Atlas"] = [inbox(), send("mara"), DONE]
        self.plays["Mara"] = [inbox(), {"content": "x", "hold": hold}]
        await self.tell("Nova", send("atlas"), DONE, wait=False)
        await self.until(lambda: len(self.seen.get("Mara", [])) == 2)
        nova = self.ids.pop("Nova")
        await self.client.close()
        with contextlib.closing(sqlite3.connect(next((self.tmp / "data").glob("*.db")))) as raw, raw:
            raw.execute("DELETE FROM programs WHERE id=?", (nova,))
        await self.restart()
        self.msgs.tick()
        await self.rest()
        self.assertEqual(self.chain()[0], "closed")
        self.assertFalse({"waiting", "opened"} & {m["state"] for m in self.rows(kind="question")})
        hold.set()


class UnitPauseTests(StopCase):
    def flags(self, *names):
        """(paused, own flag from before the unit pause) of each."""
        out = []
        for name in names:
            row = self.db.one("SELECT p.paused, t.own_paused FROM programs p JOIN team_programs t ON t.program_id=p.id WHERE p.id=?", (self.ids[name],))
            out.append((row["paused"], row["own_paused"]))
        return out

    async def pause(self, unit_id, action="pause", expect=200):
        return await self.post(f"/api/teams/units/{unit_id}/{action}", expect=expect)

    async def test_it_waits_and_goes_on(self):
        unit_id = await self.team("Atlas", manager="Nova")
        hold = await self.working("Atlas", [reply_to(1), DONE])
        out = await self.pause(unit_id)
        self.assertEqual((out["changed"], out["paused_program_ids"]), (True, sorted([self.ids["Nova"], self.ids["Atlas"]])))
        hold.set()
        await self.until(lambda: self.status_of("Atlas") == "paused")
        self.assertEqual(self.rows()[0]["state"], "opened")
        program = (await self.call("GET", "/api/programs/%d" % self.ids["Atlas"]))["program"]
        self.assertEqual((program["paused"], program["paused_by"], program["own_paused"]), (True, ["Coding"], False))
        said = await self.post("/api/programs/%d/resume" % self.ids["Atlas"], expect=409)
        self.assertEqual(said["code"], "covered_by_unit")
        self.assertIn('the unit "Coding"', said["error"])
        # Nothing else of the same request is stored either.
        said = await self.put_program("Atlas", role="Changed", paused=False, expect=409)
        self.assertEqual((said["code"], self.db.one("SELECT role FROM programs WHERE id=?", (self.ids["Atlas"],))["role"]), ("covered_by_unit", "Tester"))
        await self.put_program("Atlas", role="Changed", paused=True)
        self.assertEqual(self.flags("Atlas"), [(1, 1)])
        self.db.x("UPDATE team_programs SET own_paused=0")
        self.plays["Nova"] = [inbox(), DONE]
        await self.pause(unit_id, "resume")
        await self.rest()
        self.assertEqual([m["state"] for m in self.rows()], ["answered", "opened"])
        self.assertEqual(self.flags("Nova", "Atlas"), [(0, None), (0, None)])
        entries = [(e["action"], e["detail"]["unit"], sorted(e["detail"]["slugs"])) for e in await self.log_of() if e["action"] in ("team.pause", "team.resume")]
        self.assertEqual(entries, [("team.pause", "Coding", ["atlas", "nova"]), ("team.resume", "Coding", ["atlas", "nova"])])
        self.assertEqual((await self.pause(unit_id, "resume"))["changed"], False)
        await self.pause(99, expect=404)

    async def test_a_message_for_a_paused_program_waits(self):
        unit_id = await self.team("Atlas")
        await self.unit("Nova", "Atlas", name="Both")
        await self.pause(unit_id)
        await self.tell("Nova", send("atlas"), DONE)
        self.assertEqual(self.states(), [("question", "Nova", "Atlas", "waiting")])
        self.plays["Atlas"] = [inbox(), answer(), DONE]
        await self.pause(unit_id, "resume")
        await self.rest()
        self.assertEqual(self.states()[0][3], "answered")
        # The same for the program's own pause.
        await self.post("/api/programs/%d/pause" % self.ids["Atlas"])
        await self.tell("Nova", send("atlas"), DONE)
        self.assertEqual(self.rows(kind="question")[-1]["state"], "waiting")
        self.plays["Atlas"] = [inbox(), answer(), DONE]
        await self.post("/api/programs/%d/resume" % self.ids["Atlas"])
        await self.rest()
        self.assertEqual(self.rows(kind="question")[-1]["state"], "answered")

    async def test_nested_and_overlapping_units(self):
        await self.make("Nova", "Atlas", "Mara")
        top = await self.unit(name="Top", manager="Nova")
        below = (await self.change({"op": "unit.add", "name": "Below", "parent_id": top}))["created"]["unit_ids"][0]
        await self.change({"op": "member.add", "unit_id": below, "program_id": self.ids["Atlas"]})
        other = await self.unit("Atlas", "Mara", name="Other")
        await self.post("/api/programs/%d/pause" % self.ids["Mara"])            # by itself
        await self.pause(top)
        self.assertEqual(self.flags("Nova", "Atlas", "Mara"), [(1, 0), (1, 0), (1, None)])
        await self.pause(other)
        self.assertEqual(self.flags("Nova", "Atlas", "Mara"), [(1, 0), (1, 0), (1, 1)])
        # Looked up for one program without everything else that is loaded with the units: it has to say the same.
        everybody = policy.paused_by(teams.load(self.db))
        self.assertEqual(everybody[self.ids["Atlas"]], ["Top", "Other"])
        self.assertEqual({p: teams.covering(self.db, p) for p in self.ids.values()}, {p: everybody.get(p, []) for p in self.ids.values()})
        await self.pause(top, "resume")
        self.assertEqual(self.flags("Nova", "Atlas", "Mara"), [(0, None), (1, 0), (1, 1)])      # Atlas is still in the other one
        await self.pause(other, "resume")
        self.assertEqual(self.flags("Nova", "Atlas", "Mara"), [(0, None), (0, None), (1, None)])         # Mara keeps its own
        # Moves: into a paused unit, out of it, and a paused unit that is deleted.
        await self.pause(other)
        out = await self.change({"op": "member.add", "unit_id": other, "program_id": self.ids["Nova"]})
        self.assertEqual((out["pausing"], out["resuming"]), ([self.ids["Nova"]], []))
        self.assertEqual(self.flags("Nova"), [(1, 0)])
        self.assertTrue(self.runtime._state(self.ids["Nova"]).paused)
        out = await self.change({"op": "member.remove", "unit_id": other, "program_id": self.ids["Nova"]})
        self.assertEqual((out["pausing"], out["resuming"]), ([], [self.ids["Nova"]]))
        self.assertEqual(self.flags("Nova"), [(0, None)])
        self.assertFalse(self.runtime._state(self.ids["Nova"]).paused)
        out = await self.change({"op": "member.add", "unit_id": other, "program_id": self.ids["Nova"]}, dry_run=True)
        self.assertEqual((out["pausing"], out["resuming"]), ([self.ids["Nova"]], []))       # the user is told before
        self.assertEqual(self.flags("Nova"), [(0, None)])                       # a preview pauses nobody
        await self.change({"op": "unit.delete", "id": other})
        self.assertEqual(self.flags("Atlas", "Mara"), [(0, None), (1, None)])

    async def test_an_older_version_has_resumed_one(self):
        unit_id = await self.team("Nova", "Atlas")
        await self.pause(unit_id)
        await self.client.close()
        with contextlib.closing(sqlite3.connect(next((self.tmp / "data").glob("*.db")))) as raw, raw:
            raw.execute("UPDATE programs SET paused=0 WHERE id=?", (self.ids["Atlas"],))
        await self.restart()
        self.assertEqual(self.flags("Nova", "Atlas"), [(1, 0), (1, 0)])
        self.assertTrue(self.runtime.routine_blocked(self.ids["Atlas"]))
        entry = (await self.log_of("team.pause"))[-1]
        self.assertEqual((entry["actor"], entry["detail"]), ("system", {"slug": "atlas", "reason": "the unit is still paused"}))


class PageTests(StopCase):
    """What a page reads."""
    async def test_the_log(self):
        unit_id = await self.team("Nova", "Atlas")
        await self.unit("Nova", "Mara", name="Second")
        self.quiet_server()
        for to, kind, text in (("atlas", "note", "<b>one</b>"), ("atlas", "question", "two"), ("mara", "note", "three")):
            await self.act("Nova", "team_send", to=to, kind=kind, subject="s", text=text)

        async def texts(query=""):
            return [m["text"] for m in (await self.call("GET", "/api/teams/messages" + query))["messages"]]
        self.assertEqual(await texts(), ["three", "two", "<b>one</b>"])
        self.assertEqual(await texts("?kind=note"), ["three", "<b>one</b>"])
        self.assertEqual(await texts("?state=waiting&program=ATLAS"), ["two", "<b>one</b>"])
        self.assertEqual(await texts("?program=mara"), ["three"])
        self.assertEqual(await texts("?program=%25"), [])
        self.assertEqual(await texts("?chain=2"), ["two"])
        self.assertEqual(await texts("?before=3&limit=1"), ["two"])
        self.assertTrue((await self.call("GET", "/api/teams/messages?limit=2"))["has_more"])
        self.assertFalse((await self.call("GET", "/api/teams/messages?limit=3"))["has_more"])
        await self.change({"op": "member.remove", "unit_id": unit_id, "program_id": self.ids["Nova"]})
        self.assertEqual(await texts(f"?unit={unit_id}"), ["two", "<b>one</b>"])
        for query, status in (("?unit=99", 404), ("?limit=x", 400), ("?before=-", 400), ("?program=" + "x" * 300, 400)):
            await self.call("GET", "/api/teams/messages" + query, expect=status)
        await self.call("GET", "/api/teams/chains/99", expect=404)
        self.assertIsNone((await self.call("GET", "/api/teams/messages?kind=outcome"))["messages"][0]["from"])
        one = (await self.call("GET", "/api/teams/messages?limit=1&kind=note"))["messages"][0]
        self.assertEqual(set(one), {"id", "chain_id", "hop", "level", "kind", "from", "to", "reply_to", "subject", "text", "may_carry_text_of",
                                    "state", "reason", "attempts", "created_at", "opened_at", "ended_at"})
        self.assertEqual(set(one["from"]), {"id", "slug", "name", "model"})

    async def test_release(self):
        await self.team("Nova", "Atlas")
        for body, status in (({"program_id": "x"}, 400), ({"program_id": True}, 400), ({"program_id": 2**70}, 400), ({"program_id": 99}, 404)):
            await self.post("/api/teams/release", body, expect=status)
        self.assertEqual(await self.release(), [])
        await self.stop("Nova"), await self.stop("Atlas")
        self.assertEqual(await self.release(), [self.ids["Nova"], self.ids["Atlas"]])

    async def test_the_audit_log_has_filters(self):
        await self.team("Nova", "Atlas")
        await self.tell("Nova", send("atlas", "note"), DONE)

        async def found(query):
            return [(e["actor"], e["action"]) for e in (await self.call("GET", "/api/audit?limit=200" + query))["entries"]]
        self.assertEqual(await found("&actor=program:nova"), [("program:nova", "team.send")])
        self.assertEqual({a.split(".")[0] for _, a in await found("&action=team")}, {"team"})
        self.assertEqual(await found("&action=team.send"), [("program:nova", "team.send")])
        self.assertEqual(await found("&action=tea"), [])
        entries = (await self.call("GET", "/api/audit?limit=3"))["entries"]
        older = (await self.call("GET", "/api/audit?limit=3&before=%d" % entries[-1]["id"]))["entries"]
        self.assertEqual(len(older), 3)
        self.assertLess(older[0]["id"], entries[-1]["id"])
        await self.call("GET", "/api/audit?before=x", expect=400)

    async def test_it_cannot_be_switched_on_without_the_constant(self):
        """Nothing reaches a user of a version without the page, whatever the database says."""
        await self.team("Nova", "Atlas")
        self.quiet_server()
        await self.act("Nova", "team_send", to="atlas", kind="question", subject="s", text="t")
        with mock.patch.object(teams, "UI_AVAILABLE", False):
            self.deliver()
            await self.rest()
            await self.tell("Nova", send("atlas"), DONE)
            self.assertNotIn("team_send", self.offered_to("Nova"))
            self.assertIn("Unknown tool", self.tools_of("Nova")[0][2])
            self.assertEqual(self.states(), [("question", "Nova", "Atlas", "waiting")])
            self.assertNotIn("Atlas", self.seen)
            self.assertEqual(self.db.get_setting("team_enabled"), "1")
        self.assertEqual(runtime_mod.STOP_REASONS.keys(), {"chain", "cancelled", "time", "closed"})


if __name__ == "__main__":
    unittest.main()
