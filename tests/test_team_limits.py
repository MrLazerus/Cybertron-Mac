"""Loops, floods and the budget of the messages between programs (server/cybertron/team_messages.py): every
limit, what does not help against it, and what is kept in the log. How messages normally go:
test_team_messages.py."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_team_messages as T  # noqa: E402
import test_team_stops as Stops  # noqa: E402
from test_team_messages import DONE, answer, call, calls, inbox, send  # noqa: E402

from cybertron import runtime as runtime_mod  # noqa: E402
from cybertron import team_messages, teams  # noqa: E402


class LimitCase(Stops.StopCase):
    async def send(self, one, two, kind="note", ok=True, run=None):
        args = {"to": two.lower(), "kind": kind, "subject": "s", "text": "t"}
        out = await (self.act(one, "team_send", **args) if run is None else self.in_run(run, "team_send", **args))
        self.assertEqual(out["ok"], ok, out["text"])
        return out["text"]

    def age(self, hours, table="team_messages"):
        """Everything in it is this much older, or newer."""
        shift = "%+d minutes" % (-hours * 60)
        self.db.x(f"UPDATE {table} SET created_at=strftime('%Y-%m-%dT%H:%M:%fZ', created_at, ?)", (shift,))
        if table == "team_runs":
            self.db.x("UPDATE team_runs SET ended_at=strftime('%Y-%m-%dT%H:%M:%fZ', ended_at, ?) WHERE ended_at IS NOT NULL", (shift,))
        self.assertEqual(self.db.q(f"SELECT 1 FROM {table} WHERE created_at IS NULL"), [])

    def read_all(self):
        """As if everybody had read everything, so that only the other limits are left."""
        self.db.x("UPDATE team_messages SET state='opened' WHERE kind='note'")
        self.db.x("UPDATE team_messages SET state='done' WHERE kind IN ('question','task')")


class LoopTests(LimitCase):
    def test_the_defaults(self):
        """The owner has decided on these; "work_minutes_per_run" came later."""
        self.assertEqual({name: default for name, (default, _, _) in teams.LIMITS.items()}, {
            "hops": 8, "chain_messages": 40, "chain_messages_per_program": 20, "messages_per_hour_per_link": 12, "messages_per_hour_per_program": 40,
            "waiting_requests": 20, "waiting_requests_per_sender": 5, "unread_notes_per_sender": 5, "escalations_per_hour": 6, "parallel_runs": 3,
            "model_calls_per_run": 40, "work_minutes_per_run": 120, "runs_per_hour": 40, "runs_per_day": 200, "model_calls_per_day": 2000, "share_percent": 50,
            "user_wait_hours": 24, "open_hours": 24, "finish_days": 7, "subject_chars": 200, "text_chars": 8000})

    async def test_two_that_always_ask_back(self):
        """Nobody has to notice it: after 8 hops no further request is possible, and everything ends."""
        await self.team("Nova", "Atlas")
        asks = {"Nova": send("atlas"), "Atlas": send("nova")}
        said = []

        def script(name):
            def next_step(body):
                last = body["messages"][-1]
                if last["role"] == "tool" and last["content"].startswith("Not sent: "):
                    said.append(last["content"])
                if last["role"] == "user":
                    return inbox()
                if last["role"] == "tool" and last["content"].startswith("From"):
                    return dict(asks[name], tool_calls=send({"Nova": "atlas", "Atlas": "nova"}[name])["tool_calls"])
                return DONE
            return [next_step] * 500
        self.plays = {"Nova": [send("atlas"), DONE, *script("Nova")], "Atlas": script("Atlas")}
        await self.tell("Nova", wait=False)
        await self.rest(60)
        # First the share of the one who started it is used up, and everything waits. The user gives more.
        self.assertEqual(len(self.runs(kind="wake")), 20)
        self.assertEqual(self.chain(), ("open", None))
        await self.on(share_percent=100, runs_per_hour=100)
        await self.rest(60)
        self.assertEqual(max(m["hop"] for m in self.rows()), 8)
        self.assertEqual({m["hop"] for m in self.rows(kind="question")}, set(range(1, 9)))
        self.assertLessEqual(len(self.rows()), 40)
        self.assertEqual(said[:1], ["Not sent: this chain of messages has gone back and forth 8 times, which is the limit. Finish with what you have, or tell the user."])
        self.assertEqual(self.chain(), ("done", None))
        self.assertLessEqual(len(self.runs(kind="wake")), 40)
        self.assertEqual([m for m in self.rows() if m["state"] in ("waiting", "opened") and m["kind"] == "question"], [])
        self.assertIn("hops", [e["detail"].get("limit") for e in await self.log_of("team.limit")])

    async def test_a_circle_of_three(self):
        await self.team("Nova", "Atlas", "Mara")
        await self.on(hops=4, share_percent=100)
        after = {"Nova": "atlas", "Atlas": "mara", "Mara": "nova"}

        def script(name):
            def next_step(body):
                last = body["messages"][-1]
                if last["role"] == "user":
                    return inbox()
                return send(after[name]) if last["role"] == "tool" and last["content"].startswith("From") else DONE
            return [next_step] * 200
        self.plays = {name: script(name) for name in after}
        self.plays["Nova"] = [send("atlas"), DONE, *self.plays["Nova"]]
        await self.tell("Nova", wait=False)
        await self.rest(60)
        self.assertEqual({m["hop"] for m in self.rows(kind="question")}, {1, 2, 3, 4})
        self.assertLessEqual(len(self.rows()), 40)
        self.assertEqual(self.chain(), ("done", None))

    async def test_an_old_message_does_not_start_the_count_again(self):
        """The hop of a wake run is the highest one it has opened, and the one it was started with."""
        await self.team("Nova", "Atlas")
        self.quiet_server()
        await self.send("Nova", "Atlas", "question")
        self.db.x("UPDATE team_messages SET hop=8")
        self.assertTrue(self.start("Atlas"))
        run = self.runs(kind="wake")[0]
        self.assertEqual(run["hop"], 8)
        out = await self.send("Atlas", "Nova", "question", ok=False, run=team_messages.TeamRun(self.ids["Atlas"], "wake", "message", id=run["id"]))
        self.assertIn("gone back and forth 8 times", out)
        await self.send("Atlas", "Nova", run=team_messages.TeamRun(self.ids["Atlas"], "wake", "message", id=run["id"]))      # a note starts nothing
        await self.rest()


class FloodTests(LimitCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.team("Nova", "Atlas", "Mara", "Iris", "Lena", "Otto")
        self.quiet_server()

    async def test_unread_notes(self):
        for _ in range(5):
            await self.send("Nova", "Atlas")
        self.assertIn("atlas has not read your last 5 notes yet.", await self.send("Nova", "Atlas", ok=False))
        await self.send("Mara", "Atlas")                # the others still can
        await self.send("Nova", "Mara")
        await self.act("Atlas", "team_inbox")
        await self.send("Nova", "Atlas")

    async def test_waiting_requests(self):
        for _ in range(5):
            await self.send("Nova", "Atlas", "question")
        self.assertIn("atlas has not got to your last 5 requests yet.", await self.send("Nova", "Atlas", "question", ok=False))
        for name in ("Mara", "Iris", "Lena"):
            for _ in range(5):
                await self.send(name, "Atlas", "question")
        self.assertIn("atlas has too many requests waiting.", await self.send("Otto", "Atlas", "question", ok=False))
        await self.send("Otto", "Atlas")                # notes have their own limit

    async def test_by_the_hour_on_one_link(self):
        for _ in range(12):
            await self.send("Nova", "Atlas")
            self.read_all()
        said = await self.send("Nova", "Atlas", "question", ok=False)
        self.assertRegex(said, r"^Not sent: you have sent 12 messages to this program within an hour, which is the limit\. Try again after \d\d:\d\d UTC\.$")
        await self.send("Nova", "Mara")
        await self.send("Atlas", "Nova")
        # Neither another run nor a restart helps; time does.
        await self.restart()
        self.quiet_server()
        await self.send("Nova", "Atlas", ok=False)
        self.age(1)
        await self.send("Nova", "Atlas")

    async def test_by_the_hour_for_one_program(self):
        sent = 0
        for to in ("Atlas", "Mara", "Iris", "Lena"):
            for _ in range(12):
                if sent < 40:
                    await self.send("Nova", to)
                    self.read_all()
                    sent += 1
        said = await self.send("Nova", "Otto", ok=False)
        self.assertIn("you have sent 40 messages within an hour, which is the limit.", said)
        await self.send("Mara", "Otto")
        # Setting the clock back does not help: what is in the future counts too.
        self.age(-5)
        await self.send("Nova", "Otto", ok=False)
        self.age(5 + 1)
        await self.send("Nova", "Otto")

    async def test_deleting_the_log_does_not_help(self):
        for _ in range(12):
            await self.send("Nova", "Atlas")
            self.read_all()
        with mock.patch.object(team_messages, "KEEP_MESSAGES", 0), mock.patch.object(team_messages, "KEEP_BYTES", 0):
            self.msgs.prune()
        self.assertEqual(len(self.rows()), 12)
        await self.send("Nova", "Atlas", ok=False)

    async def test_messages_in_one_chain(self):
        """Always with room for the replies that are still owed."""
        await self.on(chain_messages=7, chain_messages_per_program=4)
        run = team_messages.TeamRun(self.ids["Nova"], "own", "user")
        for to in ("Atlas", "Mara", "Iris"):
            await self.send("Nova", to, "question", run=run)            # three, and three replies: one is left
        self.assertIn("this chain has reached its limit of 7 messages.", await self.send("Nova", "Lena", "question", ok=False, run=run))
        await self.send("Nova", "Lena", run=run)
        self.assertIn("this chain has reached its limit of 7 messages.", await self.send("Nova", "Lena", ok=False, run=run))
        await self.on(chain_messages=40)
        self.assertIn("you have sent 4 messages in this chain, which is the limit.", await self.send("Nova", "Lena", ok=False, run=run))
        other = team_messages.TeamRun(self.ids["Nova"], "own", "user")
        await self.send("Nova", "Lena", run=other)      # another chain

    async def test_a_program_that_only_sends(self):
        """What a single run can do at most, if it tries everything."""
        self.deliver()
        self.plays["Nova"] = [calls(*(("team_send", dict(to=to, kind=kind, subject="s", text="t")) for _ in range(12)
                                      for to in ("atlas", "mara", "iris", "lena", "otto") for kind in ("note", "question"))), DONE]
        await self.tell("Nova", wait=False)
        await self.rest(60)
        self.assertLessEqual(len(self.rows(from_id=self.ids["Nova"])), 20)
        self.assertEqual([m for m in self.rows(kind="question") if m["state"] in ("waiting", "opened")], [])
        # ... and the audit log does not fill with it: one entry for each pair and reason.
        entries = [e for e in await self.log_of() if e["action"] in ("team.limit", "team.refused")]
        self.assertLessEqual(len(entries), 10)
        seen = {}
        for e in entries:
            key = (e["detail"]["to"], e["detail"].get("limit"))
            self.assertNotIn(key, seen)
            seen[key] = e

    async def test_the_count_of_refusals(self):
        clock = [1000.0]
        with mock.patch.object(team_messages.time, "monotonic", lambda: clock[0]):
            for _ in range(5):
                await self.send("Nova", "Nobody", ok=False)
            await self.act("Nova", "team_send", to="somebody else", kind="note", subject="s", text="t")
            clock[0] += 601
            await self.send("Nova", "Nobody", ok=False)
        found = [e["detail"] for e in await self.log_of("team.refused")]
        self.assertEqual(found, [{"tool": "team_send", "reason": "unknown"}, {"tool": "team_send", "reason": "unknown", "also_refused_since_the_last_entry": 5}])


class BudgetTests(LimitCase):
    async def ask(self, *names, by="Nova"):
        """One question to each, every one in a chain of its own."""
        for name in names:
            await self.send(by, name, "question")

    async def test_three_at_the_same_time(self):
        await self.team("Nova", "Atlas", "Mara", "Iris", "Lena")
        hold = asyncio.Event()
        for name in ("Atlas", "Mara", "Iris"):
            self.plays[name] = [inbox(), {"content": "x", "hold": hold}, answer(), DONE]
        self.plays["Atlas"] = [inbox(), call("ask_user", question="May I?"), {"content": "x", "hold": hold}, answer(), DONE]
        self.quiet_server()
        await self.ask("Mara", "Iris", "Atlas", "Lena")
        waiting = asyncio.Event()
        play = self.plays["Atlas"]
        play[1] = {**play[1], "hold": waiting}
        self.deliver()
        await self.until(lambda: all(len(self.seen.get(n, [])) == 2 for n in ("Atlas", "Mara", "Iris")))
        self.msgs.tick()
        await self.looked()
        self.assertEqual(len([r for r in self.runs(kind="wake") if r["outcome"] is None]), 3)
        self.assertNotIn("Lena", self.seen)
        # One that waits for the user does not keep the others from working.
        waiting.set()
        await self.until(lambda: self.status_of("Atlas") == "waiting_user")
        await self.until(lambda: "Lena" in self.seen)
        hold.set()
        await self.call("POST", "/api/programs/%d/messages" % self.ids["Atlas"], {"text": "yes"})
        await self.rest()

    async def test_runs_by_the_hour_and_the_day(self):
        await self.team("Nova", "Atlas", "Mara")
        await self.on(runs_per_hour=4, runs_per_day=6, share_percent=100)
        self.plays["Atlas"] = [s for _ in range(20) for s in (inbox(), answer("x", "done"), DONE)]
        self.plays["Mara"] = [s for _ in range(20) for s in (inbox(), answer("x", "done"), DONE)]
        self.plays["Nova"] = [s for _ in range(20) for s in (inbox(), DONE)]
        self.quiet_server()
        for n in range(5):
            await self.ask("Atlas")
        self.deliver()
        await self.rest()
        self.assertEqual(len(self.runs(kind="wake")), 4)
        activity = (await self.call("GET", "/api/teams"))["activity"]
        self.assertEqual((activity["runs_last_hour"], activity["runs_last_day"], activity["reached"]), (4, 4, ["runs_per_hour"]))
        self.assertEqual((await self.call("GET", "/api/state"))["teams"]["needs_you"], 1)
        # A restart does not give a new budget. (The programs are held then; the user releases them.)
        await self.restart()
        await self.release()
        self.assertEqual(len(self.runs(kind="wake")), 4)
        self.age(2, "team_runs")
        self.msgs.tick()
        await self.rest()
        self.assertEqual(len(self.runs(kind="wake")), 6)
        self.assertEqual((await self.call("GET", "/api/teams"))["activity"]["reached"], ["runs_per_day"])
        self.age(-30, "team_runs")                      # the clock was set back
        self.msgs.tick()
        await self.rest()
        self.assertEqual(len(self.runs(kind="wake")), 6)
        self.age(30 + 25, "team_runs")
        self.msgs.tick()
        await self.rest()
        self.assertGreater(len(self.runs(kind="wake")), 6)

    async def test_model_calls_by_the_day(self):
        await self.team("Nova", "Atlas")
        await self.on(model_calls_per_day=10, share_percent=100)
        self.plays["Atlas"] = [inbox(), *[call("file_list", path=".") for _ in range(9)], answer(), DONE]
        await self.tell("Nova", send("atlas"), DONE)
        # A run in progress may finish; the next one does not begin.
        self.assertEqual(self.runs(kind="wake")[0]["model_calls"], 12)
        self.assertEqual(self.states(), [("question", "Nova", "Atlas", "answered"), ("reply", "Atlas", "Nova", "waiting")])
        self.assertEqual((await self.call("GET", "/api/teams"))["activity"], {
            "runs_last_hour": 1, "runs_last_day": 1, "model_calls_last_day": 12, "reached": ["model_calls_per_day"]})
        # The user's own runs are not part of it.
        await self.tell("Nova")
        self.assertEqual(self.runs(kind="wake")[0]["model_calls"], 12)
        self.plays["Nova"] = [inbox(), DONE]
        await self.on(model_calls_per_day=100)
        await self.rest()
        self.assertEqual(self.states()[1][3], "opened")

    async def test_condensing_counts_too(self):
        await self.team("Nova", "Atlas")
        self.quiet_server()
        await self.ask("Atlas")
        run_id = self.db.x("INSERT INTO team_runs(kind, program_id, chain_id, level, created_at) VALUES('wake',?,1,'read','x')", (self.ids["Atlas"],))
        state = self.runtime._state(self.ids["Atlas"])
        state.team = team_messages.TeamRun(self.ids["Atlas"], "wake", "message", id=run_id)
        self.runtime._count_call(self.ids["Atlas"])
        state.team = None
        self.assertEqual(self.runs(id=run_id)[0]["model_calls"], 1)

    async def test_the_share_of_one_program(self):
        """Half of the budget for what one program sets off, also through others. The rest is for everybody else."""
        await self.team("Nova", "Atlas", "Mara", "Iris")
        await self.on(runs_per_hour=8)
        done = [s for _ in range(20) for s in (inbox(), answer("", "done"), DONE)]
        self.plays["Atlas"] = [s for _ in range(20) for s in (inbox(), send("mara"), answer("", "done"), DONE)]
        self.plays["Mara"], self.plays["Iris"] = list(done), [s for _ in range(20) for s in (inbox(), DONE)]
        self.quiet_server()
        await self.ask("Atlas", "Atlas", "Atlas")
        self.deliver()
        await self.rest()
        charged = [r["charged_to"] for r in self.runs(kind="wake")]
        self.assertEqual(charged, [self.ids["Nova"]] * 4)               # although Atlas made some of them
        self.assertEqual((await self.call("GET", "/api/teams"))["activity"]["reached"], [])
        self.plays["Nova"], self.plays["Iris"] = [inbox(), answer("", "done"), DONE], []
        await self.tell("Iris", send("nova"), DONE)
        self.assertEqual(self.runs(kind="wake")[4]["charged_to"], self.ids["Iris"])
        self.assertEqual(self.rows(from_id=self.ids["Iris"])[0]["state"], "done")

    async def test_a_run_that_was_called_off_costs_nothing(self):
        await self.team("Nova", "Atlas")
        await self.on(runs_per_hour=1, share_percent=100)
        self.quiet_server()
        await self.ask("Atlas")
        self.assertTrue(self.start("Atlas"))
        await self.runtime.stop(self.ids["Atlas"])
        self.assertEqual(self.runs(kind="wake")[0]["outcome"], "cancelled")
        self.assertEqual(self.msgs.activity()["runs_last_hour"], 0)
        self.plays["Atlas"] = [inbox(), answer(), DONE]
        self.deliver()
        await self.release()
        self.assertEqual(self.rows(kind="question")[0]["state"], "answered")


class TimeTests(LimitCase):
    async def minutes(self, count):
        """So much time passes, as ``tick`` sees it, which comes every 30 seconds."""
        for _ in range(count * 2):
            self.msgs._ticked -= 30
            self.msgs.tick()
        await asyncio.sleep(0.02)

    async def test_a_run_that_never_ends(self):
        """Three of them would keep everybody else's messages waiting."""
        await self.team("Nova", "Atlas")
        await self.on(work_minutes_per_run=10)
        hold = await self.working("Atlas", [])
        await self.minutes(9)
        self.assertIsNone(self.runs(kind="wake")[0]["outcome"])
        self.plays["Nova"] = [inbox(), DONE]
        await self.minutes(2)
        await self.rest()
        hold.set()
        # Not again, because it would take as long again. Who asked is told, and others can go on asking.
        self.assertEqual([r["outcome"] for r in self.runs(program_id=self.ids["Atlas"])], ["stopped"])
        self.assertEqual(self.states(), [("question", "Nova", "Atlas", "unanswered"), ("outcome", None, "Nova", "opened")])
        self.assertIn(runtime_mod.STOP_REASONS["time"], self.chat("Atlas", "notice"))
        self.assertIsNone(self.hold("Atlas"))

    async def test_a_run_that_never_ends_and_has_opened_nothing(self):
        """Like one that ends without having looked: the message gets a second run, and no third."""
        await self.team("Nova", "Atlas")
        await self.on(work_minutes_per_run=10)
        self.plays["Atlas"] = [{"content": "thinking", "hold": (hold := asyncio.Event())}] * 9
        await self.tell("Nova", send("atlas"), DONE, inbox(), DONE, wait=False)
        for count in (1, 2):
            await self.until(lambda: len(self.seen.get("Atlas", [])) == count)
            self.assertEqual(self.rows()[0]["state"], "waiting")
            await self.minutes(11)
            await self.until(lambda: self.runs(program_id=self.ids["Atlas"])[count - 1]["outcome"])
        await self.rest()
        hold.set()
        self.assertEqual([r["outcome"] for r in self.runs(program_id=self.ids["Atlas"])], ["stopped", "stopped"])
        self.assertEqual((self.rows()[0]["state"], self.outcomes("Nova")), ("undelivered", [(1, "undelivered")]))

    async def test_time_that_does_not_count(self):
        await self.team("Nova", "Atlas")
        await self.on(work_minutes_per_run=10)
        self.plays["Atlas"] = [inbox(), call("ask_user", question="Which?"), {"content": "x", "hold": (hold := asyncio.Event())}, answer(), DONE]
        await self.tell("Nova", send("atlas"), DONE, wait=False)
        await self.until(lambda: self.status_of("Atlas") == "waiting_user")
        await self.minutes(30)                                  # it waits for the user
        self.assertEqual(self.status_of("Atlas"), "waiting_user")
        await self.call("POST", "/api/programs/%d/messages" % self.ids["Atlas"], {"text": "this one"})
        await self.until(lambda: len(self.seen["Atlas"]) == 3)
        await self.minutes(30)                                  # and now the user has joined it
        hold.set()
        await self.rest()
        self.assertEqual(self.rows()[0]["state"], "answered")

    async def test_waiting_for_the_user_again_and_again(self):
        """The 24 hours are for the run, not for each question in it."""
        await self.team("Nova", "Atlas")
        left, wait_for = [], asyncio.wait_for

        async def nobody(future, timeout):
            left.append(round(timeout / 3600, 1))
            self.runtime.wake_run(self.ids["Atlas"]).waited += 10 * 3600
            return await wait_for(future, 0)
        self.plays["Atlas"] = [inbox(), *(call("ask_user", question="And now %d?" % n) for n in range(4)), answer(), DONE]
        with mock.patch.object(runtime_mod, "asyncio", mock.Mock(wraps=asyncio, wait_for=nobody, TimeoutError=asyncio.TimeoutError,
                                                                 CancelledError=asyncio.CancelledError, Event=asyncio.Event, Future=asyncio.Future,
                                                                 Task=asyncio.Task, QueueFull=asyncio.QueueFull)):
            await self.tell("Nova", send("atlas"), DONE, wait=False)
            await self.rest(20)
        self.assertEqual(left[:4], [24.0, 14.0, 4.0, 0.0])
        self.assertEqual(self.rows()[0]["state"], "answered")

    async def test_one_that_does_not_answer_holds_nobody_up(self):
        """Hex has stopped its own tool daemon, so asking about it takes the whole time limit. Once, not for
        each of its messages."""
        await self.team("Nova", "Atlas", "Hex", "Hoax")
        self.quiet_server()
        for _ in range(5):
            await self.send("Hoax", "Hex", "question")
        await self.send("Nova", "Atlas", "question")
        known, asked = self.ctx.programs.access_is_known, []

        async def slow(program_id, running=False):
            if program_id == self.ids["Hex"]:
                asked.append(program_id)
                return False
            return await known(program_id, running)
        self.plays["Atlas"] = [inbox(), answer(), DONE]
        with mock.patch.object(self.ctx.programs, "access_is_known", slow):
            with mock.patch.object(self.msgs, "poke"):          # otherwise the start of Atlas lets it look again
                await self.msgs.pump()
            self.assertEqual(len(asked), 1)
            self.deliver()
            await self.rest()
        self.assertEqual(self.rows(to_id=self.ids["Atlas"])[0]["state"], "answered")
        self.assertEqual({r["state"] for r in self.rows(to_id=self.ids["Hex"])}, {"waiting"})

    async def test_a_program_with_a_step_limit_of_one(self):
        """Reading, answering and ending take more than one step. The user's own limit is for the user's runs."""
        await self.team("Nova", "Atlas")
        await self.put_program("Atlas", max_steps=1)
        self.plays["Atlas"] = [inbox(), answer(), DONE]
        await self.tell("Nova", send("atlas"), DONE)
        self.assertEqual(self.rows()[0]["state"], "answered")


class RetentionTests(LimitCase):
    def test_answers_are_found_without_reading_everything(self):
        """Asked for every request that is open or has ended, with every change."""
        plan = self.db.q("EXPLAIN QUERY PLAN SELECT m.id FROM team_messages m WHERE NOT EXISTS "
                         "(SELECT 1 FROM team_messages r WHERE r.reply_to=m.id AND r.state='waiting')")
        self.assertIn("idx_team_messages_reply", plan[-1]["detail"])

    async def test_what_is_kept(self):
        """The newest 10,000 messages and 64 MB of text; never something that still counts."""
        self.assertEqual((team_messages.KEEP_MESSAGES, team_messages.KEEP_BYTES), (10_000, 64 * 1024 * 1024))
        await self.team("Nova", "Atlas")
        self.quiet_server()
        for _ in range(4):
            await self.send("Nova", "Atlas")
            self.read_all()
        await self.send("Nova", "Atlas")                # not read yet
        await self.send("Nova", "Atlas", "question")
        self.age(100)
        self.db.x("UPDATE team_runs SET created_at='2026-01-01T00:00:00.000Z', ended_at='2026-01-01T00:00:00.000Z'")
        run = team_messages.TeamRun(self.ids["Atlas"], "own", "user")
        await self.in_run(run, "team_inbox", message_id=None)
        self.db.x("UPDATE team_messages SET opened_at='2026-01-01T00:00:00.000Z' WHERE id=2")
        await self.in_run(run, "team_inbox", message_id=2)
        with mock.patch.object(team_messages, "KEEP_MESSAGES", 5):
            self.msgs.prune()
        # The question has expired meanwhile, which made 7. The oldest two that nothing depends on are gone.
        self.assertEqual([m["id"] for m in self.rows()], [2, 4, 5, 6, 7])
        with mock.patch.object(team_messages, "KEEP_BYTES", 2):
            self.msgs.prune()
        # 2 and 5 are open in a run that goes on. 6 and 7 are of a chain that is not finished.
        self.assertEqual([m["id"] for m in self.rows()], [2, 5, 6, 7])
        self.msgs.end(run, "done")
        with mock.patch.object(team_messages, "KEEP_MESSAGES", 0):
            self.msgs.prune()
        self.assertEqual([(m["id"], m["kind"], m["state"]) for m in self.rows()], [(6, "question", "expired"), (7, "outcome", "waiting")])
        self.assertEqual(self.exposure("Atlas"), ["Nova"])
        self.assertEqual([r["chain_id"] for r in self.db.q("SELECT DISTINCT chain_id FROM team_runs WHERE chain_id IS NOT NULL")], [6])
        self.assertEqual([r["id"] for r in self.db.q("SELECT id FROM team_chains")], [6])
        self.assertEqual(self.db.q("SELECT * FROM team_opened o WHERE NOT EXISTS (SELECT 1 FROM team_messages m WHERE m.id=o.message_id)"), [])
        self.assertEqual(json.loads(self.rows()[0]["via"]), [])


if __name__ == "__main__":
    unittest.main()
