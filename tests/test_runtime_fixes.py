"""Regression tests for the reviewed runtime defects: ask_user vs. the queue, context overflow,
queue persistence, routine overlap, truncated tool calls, empty bubbles, id-less parallel tool
calls, the kill switch, reasoning-echo modes, stream_options memory and cron across DST."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_runtime_support as S  # noqa: E402
import test_runtime_loop as L  # noqa: E402

from cybertron import compact, runtime as runtime_mod, scheduler  # noqa: E402
from cybertron.llm import LLMError, ProviderConfig, ToolCallAssembler  # noqa: E402
from cybertron.runtime import Runtime, is_context_overflow, reasoning_fallback  # noqa: E402
from cybertron.scheduler import Scheduler, from_iso, next_run, to_iso  # noqa: E402


class RoutineMixin:
    def add_routine(self, **over):
        row = {"program_id": self.program, "name": "Tidy", "schedule": "every 5m", "prompt": "yes, go ahead and tidy everything",
               "enabled": 1}
        row.update(over)
        return self.db.x("INSERT INTO routines(%s) VALUES(%s)" % (", ".join(row), ", ".join("?" for _ in row)),
                         tuple(row.values()))

    def routine(self, rid):
        return self.db.one("SELECT * FROM routines WHERE id=?", (rid,))

    def pending(self):
        return self.db.q("SELECT * FROM pending_inputs ORDER BY message_id")


# -- 15: ask_user is only ever answered by the user, after the question ------------------------

class AskUserTests(RoutineMixin, L.Base):
    async def test_routine_fired_while_the_question_is_composed_is_not_the_answer(self):
        rid = self.add_routine()
        hold = asyncio.Event()
        self.stub.script += [
            {"tool_calls": [S.tool_call("ask_user", {"question": "Delete the production database?"}, "q1")], "hold": hold},
            {"content": "Left it alone."},
            {"content": "Tidied."},
        ]
        await self.rt.submit(self.program, "clean up")
        await S.wait_until(lambda: len(self.stub.requests) == 1)
        await self.rt.run_routine(rid)                      # lands in the queue mid-stream
        hold.set()
        await self.status_is("waiting_user")
        self.assertEqual([m["role"] for m in self.hist()], ["user", "assistant"])     # no tool result yet
        await self.rt.submit(self.program, "no!")
        await self.settle()
        hist = self.hist()
        S.assert_valid_transcript(hist)
        self.assertEqual((hist[2]["role"], hist[2]["tool_call_id"], hist[2]["content"]), ("tool", "q1", "no!"))
        # The routine was delivered afterwards, as its own run, with its wrapper and bookkeeping.
        self.assertEqual([m["role"] for m in hist], ["user", "assistant", "tool", "assistant", "user", "assistant"])
        self.assertTrue(hist[4]["content"].startswith('[Scheduled routine "Tidy"'))
        self.assertEqual([r["source"] for r in self.run_rows()], ["user", "routine"])
        self.assertEqual(self.routine(rid)["last_status"], "ok")
        self.assertEqual(self.pending(), [])

    async def test_message_typed_before_the_question_is_not_the_answer(self):
        hold = asyncio.Event()
        self.stub.script += [
            {"tool_calls": [S.tool_call("ask_user", {"question": "Which colour?"}, "q1")], "hold": hold},
            {"content": "Blue, and quickly."},
        ]
        await self.rt.submit(self.program, "paint it")
        await S.wait_until(lambda: len(self.stub.requests) == 1)
        await self.rt.submit(self.program, "and hurry up")      # steering, written before the question existed
        hold.set()
        await self.status_is("waiting_user")
        await self.rt.submit(self.program, "blue")
        await self.settle()
        hist = self.hist()
        S.assert_valid_transcript(hist)
        self.assertEqual([(m["role"], m["content"]) for m in hist[2:4]], [("tool", "blue"), ("user", "and hurry up")])
        self.assertEqual(len(self.run_rows()), 1)


# -- 16: context budget, calibration and overflow recovery -------------------------------------

class BudgetTests(unittest.IsolatedAsyncioTestCase):
    def test_defaults_are_the_spec_rule(self):
        self.assertEqual(compact.history_budget(64000, 4000), 44000)
        self.assertEqual(compact.history_budget(64000, 60000), 4000)       # floor, but never past the window
        self.assertEqual(compact.history_budget(1000, 0), 750)

    def test_output_reserve_is_set_aside(self):
        # The dev VM's provider: 75 % of 32000 is more than what 8192 output tokens leave over.
        budget = compact.history_budget(32000, 5000, reserve_tokens=8192)
        self.assertLess(budget + 5000 + 8192, 32000)
        self.assertEqual(budget, 32000 - 8192 - 640 - 5000)
        # Plenty of room: the 75 % rule still decides.
        self.assertEqual(compact.history_budget(64000, 4000, reserve_tokens=4096), 44000)
        # A misconfigured reserve cannot drive the budget negative or take the whole window.
        self.assertGreater(compact.history_budget(8000, 1000, reserve_tokens=999999), 0)
        self.assertLessEqual(compact.history_budget(8000, 1000, reserve_tokens=999999) + 1000, 4000)
        # The floor respects overhead + reserve.
        tight = compact.history_budget(10000, 4500, reserve_tokens=5000)
        self.assertLessEqual(tight, max(500, 10000 - 5000 - 4500))

    def test_ratio_scales_the_budget(self):
        plain = compact.history_budget(64000, 4000, 4096)
        dense = compact.history_budget(64000, 4000, 4096, ratio=3.0)
        self.assertEqual(dense, int(48000 / 3) - 4000)
        self.assertLess(dense, plain)
        self.assertEqual(compact.clamp_ratio(0.2), 1.0)
        self.assertEqual(compact.clamp_ratio(99), compact.MAX_RATIO)
        self.assertEqual(compact.clamp_ratio(float("nan")), 1.0)
        self.assertEqual(compact.history_budget(64000, 4000, 4096, ratio=0.1), plain)

    def test_hard_clip_cuts_the_biggest_bodies_of_any_role(self):
        big_args = json.dumps({"path": "a", "content": "y" * 50000})
        messages = [
            {"role": "user", "content": "short question"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "file_write", "arguments": big_args}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"},
            {"role": "user", "content": "字" * 60000},
        ]
        out, changed = compact.hard_clip(messages, 3000)
        self.assertTrue(changed)
        self.assertLessEqual(compact.estimate_tokens(out), 3000)
        self.assertIs(out[0], messages[0])
        self.assertIs(out[2], messages[2])
        self.assertTrue(out[3]["_truncated"] and out[1]["_truncated"])
        self.assertIn("cut to fit", out[3]["content"])
        self.assertTrue(out[3]["content"].startswith("字") and out[3]["content"].endswith("字"))
        json.loads(out[1]["tool_calls"][0]["function"]["arguments"])       # still valid JSON
        self.assertEqual(compact.sanitize(out), out)
        self.assertEqual(compact.hard_clip(messages[:1], 3000), (messages[:1], False))

    async def test_forced_compaction_ignores_the_estimate(self):
        async def summarize(request):
            return "SUMMARY"

        history = []
        for i in range(8):
            history += [{"role": "user", "content": "question %d " % i + "字" * 800},
                        {"role": "assistant", "content": "answer %d" % i}]
        self.assertEqual((await compact.compact(history, 64000, summarize, 4000))[1], "none")
        new, action = await compact.compact(history, 64000, summarize, 4000, force=True)
        self.assertEqual(action, "summarized")
        self.assertTrue(new[0]["_summary"])
        self.assertLess(len(new), len(history))

    async def test_one_giant_message_is_cut_when_nothing_can_be_summarised(self):
        async def summarize(request):
            raise AssertionError("nothing to summarise")

        history = [{"role": "user", "content": "x" * 400000}]
        new, action = await compact.compact(history, 64000, summarize, 4000, reserve_tokens=4096)
        self.assertEqual(action, "clipped")
        self.assertLessEqual(compact.estimate_tokens(new), compact.history_budget(64000, 4000, 4096))
        self.assertEqual(compact.truncated_count(new), 1)
        # Forced: aims at half the budget, even though the estimate says everything fits.
        small = [{"role": "user", "content": "字" * 60000}]
        new, action = await compact.compact(small, 64000, summarize, 4000, force=True, reserve_tokens=4096, ratio=3.0)
        self.assertEqual(action, "clipped")
        self.assertLessEqual(compact.estimate_tokens(new), compact.history_budget(64000, 4000, 4096, 3.0) // 2)

    def test_overflow_detection(self):
        def err(status, text):
            return LLMError("Model endpoint returned HTTP %s: %s" % (status, text), status=status, body=text)
        for text in ("This model's maximum context length is 64000 tokens. However, you requested 70000 tokens",
                     '{"error":{"code":"context_length_exceeded"}}', "prompt is too long: 210000 tokens > 200000 maximum",
                     "the request exceeds the available context size", "Please reduce the length of the messages",
                     "input length and max_tokens exceed context limit"):
            self.assertTrue(is_context_overflow(err(400, text)), text)
        self.assertTrue(is_context_overflow(err(413, "")))
        self.assertTrue(is_context_overflow(LLMError("Model endpoint error: context length exceeded",
                                                     body='{"error":{"message":"context length exceeded"}}')))
        for status, text in ((400, "Unrecognized request argument: reasoning_effort"), (400, "bad request"),
                             (400, "max_tokens is too large: 9000"), (429, "tokens per minute exceeded"),
                             (500, "maximum context length")):
            self.assertFalse(is_context_overflow(err(status, text)), text)


class OverflowRecoveryTests(L.Base):
    LIMIT = 40000           # the stub "model" rejects requests whose messages exceed this many chars

    def overflowing(self, body):
        if not body.get("tools"):
            return {"content": "SUMMARY of earlier work"}
        size = sum(len(m["content"]) for m in body["messages"] if isinstance(m.get("content"), str))
        if size > self.LIMIT:
            return {"status": 400, "error": "This model's maximum context length is 64000 tokens. However, your "
                                            "messages resulted in 98000 tokens. Please reduce the length."}
        return {"content": "ok"}

    def statuses(self):
        return [r["status"] for r in self.run_rows()]

    async def test_one_huge_dense_message_is_recovered_and_does_not_wedge(self):
        self.stub.default = self.overflowing
        await self.run_to_end("字" * 60000)          # estimated ~17k tokens: well "under budget"
        self.assertEqual(self.statuses(), ["done"])
        self.assertEqual(len(self.stub.requests), 2)             # rejected once, then accepted
        hist = self.hist()
        self.assertTrue(hist[0]["_truncated"])
        self.assertLess(len(hist[0]["content"]), 40000)
        self.assertEqual(hist[-1], {"role": "assistant", "content": "ok"})
        notices = [m["content"] for m in S.timeline(self.db, self.program) if m["kind"] == "notice"]
        self.assertTrue(any("shortened" in n for n in notices))
        self.assertEqual(S.timeline(self.db, self.program)[0]["content"], "字" * 60000)   # the UI keeps the original
        self.assertFalse(any("_truncated" in m for m in self.stub.requests[-1]["messages"]))
        # The next run is fine too — and no longer needs a rejected request to get there.
        await self.run_to_end("continue")
        self.assertEqual(self.statuses(), ["done", "done"])
        self.assertEqual(len(self.stub.requests), 3)

    async def test_long_history_is_summarised_on_overflow(self):
        for i in range(6):
            self.db.x("INSERT INTO history(program_id, run_id, msg, created_at) VALUES(?,?,?,?)",
                      (self.program, None, json.dumps({"role": "user", "content": "task %d " % i + "字" * 6000}), "t"))
            self.db.x("INSERT INTO history(program_id, run_id, msg, created_at) VALUES(?,?,?,?)",
                      (self.program, None, json.dumps({"role": "assistant", "content": "done %d" % i}), "t"))
        self.stub.default = self.overflowing
        await self.run_to_end("next")
        self.assertEqual(self.statuses(), ["done"])
        summaries = [r for r in self.stub.requests if not r.get("tools")]
        self.assertEqual(len(summaries), 1)
        hist = self.hist()
        self.assertTrue(hist[0]["_summary"])
        self.assertIn("SUMMARY of earlier work", hist[0]["content"])
        self.assertEqual(hist[-1]["content"], "ok")
        S.assert_valid_transcript(hist)

    async def test_still_too_big_gives_a_clear_error_once(self):
        self.stub.default = lambda body: {"status": 400, "error": "maximum context length is 10 tokens"}
        await self.run_to_end("hello")
        self.assertEqual(self.statuses(), ["error"])
        self.assertEqual(len(self.stub.requests), 2)             # one retry, not a loop
        error = [m["content"] for m in S.timeline(self.db, self.program) if m["kind"] == "error"][0]
        self.assertIn("does not fit this model's context window", error)
        self.assertIn("maximum context length is 10 tokens", error)

    async def test_real_usage_calibrates_the_estimate(self):
        row = self.db.one("SELECT * FROM providers WHERE id=?", (self.pid,))
        key = self.rt._model_key(ProviderConfig.from_row(row), "stub-model")
        await self.run_to_end("hi")                              # stub reports 11 prompt tokens: ignored/floored
        self.assertEqual(self.rt._token_ratio.get(key, 1.0), 1.0)
        estimate = compact.estimate_tokens(self.stub.requests[-1]["messages"]) + self.rt._tools_tokens
        self.stub.script.append({"content": "ok", "usage": {"prompt_tokens": estimate * 3, "completion_tokens": 1}})
        await self.run_to_end("again")
        self.assertAlmostEqual(self.rt._token_ratio[key], 3.0, delta=0.2)
        self.rt._calibrate(key, 10000, {"prompt_tokens": 10000})             # comes down slowly
        self.assertGreater(self.rt._token_ratio[key], 2.0)
        self.rt._calibrate(key, 10000, {})                                   # no usage: unchanged
        self.rt._calibrate(key, 50, {"prompt_tokens": 5000})                 # tiny request: unchanged
        self.assertGreater(self.rt._token_ratio[key], 2.0)
        self.assertLess(self.rt._token_ratio[key], 3.0)


class ReserveTests(L.Base):
    provider_over = {"context_tokens": 32000, "max_output_tokens": 8192}

    async def test_compaction_starts_before_prompt_plus_output_exceed_the_window(self):
        overhead = self.rt._tools_tokens + 2500
        filler = int((23600 - overhead) * 3.5)       # history + overhead: under 75 % (24000), over 32000 - 8192
        self.db.x("INSERT INTO history(program_id, run_id, msg, created_at) VALUES(?,?,?,?)",
                  (self.program, None, json.dumps({"role": "user", "content": "a" * (filler // 2)}), "t"))
        self.db.x("INSERT INTO history(program_id, run_id, msg, created_at) VALUES(?,?,?,?)",
                  (self.program, None, json.dumps({"role": "assistant", "content": "b" * (filler // 2)}), "t"))
        self.stub.default = lambda body: {"content": "SUMMARY" if not body.get("tools") else "ok"}
        await self.run_to_end("go on")
        agent = [r for r in self.stub.requests if r.get("tools")]
        self.assertEqual(len(agent), 1)
        self.assertLessEqual(compact.estimate_tokens(agent[0]["messages"]) + self.rt._tools_tokens + 8192, 32000)


# -- 17: the queue survives a restart ----------------------------------------------------------

class PendingPersistenceTests(RoutineMixin, L.Base):
    async def restart(self, crash=False):
        if crash:
            # Power cut: nothing gets a chance to tidy up. Detach the old runtime's tasks without
            # letting them write anything.
            for state in self.rt._states.values():
                state.deleted = True
        await self.rt.close()
        await self.boot()

    async def test_message_sent_to_a_paused_program_survives_a_restart(self):
        await self.rt.set_paused(self.program, True)
        await self.rt.submit(self.program, "please do the thing")
        self.assertEqual(len(self.pending()), 1)
        await self.restart()
        self.assertEqual(self.stub.requests, [])
        self.assertEqual(self.rt.status(self.program)["status"], "paused")
        self.stub.script.append({"content": "Did the thing."})
        await self.rt.set_paused(self.program, False)
        await self.settle()
        self.assertEqual(len(self.stub.requests), 1)
        self.assertEqual(self.stub.requests[0]["messages"][1], {"role": "user", "content": "please do the thing"})
        self.assertEqual([m["content"] for m in self.hist()], ["please do the thing", "Did the thing."])
        self.assertEqual(self.pending(), [])
        await self.restart()                                    # delivered once, never replayed
        self.assertEqual(len(self.hist()), 2)

    async def test_steering_sent_during_a_tool_call_survives_a_crash(self):
        release = asyncio.Event()

        async def slow(slug, call_id, args):
            await release.wait()
            return {"ok": True, "text": "late", "images": []}
        self.ctx.programd.handlers["shell_exec"] = slow
        self.stub.script.append({"tool_calls": [S.tool_call("shell_exec", {"command": "sleep 99"}, "c1")]})
        await self.rt.submit(self.program, "start")
        await S.wait_until(lambda: self.ctx.programd.calls)
        await self.rt.submit(self.program, "also check the logs")
        rid = self.add_routine()
        await self.rt.run_routine(rid)
        self.assertEqual(len(self.pending()), 2)
        await self.restart(crash=True)
        hist = self.hist()
        S.assert_valid_transcript(hist)                         # the dangling call was closed first
        self.assertEqual([m["role"] for m in hist], ["user", "assistant", "tool", "user"])
        self.assertEqual(hist[-1]["content"], "also check the logs")
        self.assertEqual(self.pending(), [])
        self.assertEqual(self.routine(rid)["last_status"], "skipped: server restarted")
        self.assertEqual(self.run_rows()[0]["status"], "interrupted")
        self.assertEqual(len(self.stub.requests), 1)            # nothing starts by itself at boot
        self.assertIn("server restarted before", S.timeline(self.db, self.program)[-1]["content"])
        # The next turn shows the model the message exactly once.
        await self.run_to_end("carry on")
        sent = [m["content"] for m in self.stub.requests[-1]["messages"] if m["role"] == "user"]
        self.assertEqual(sum(text.count("also check the logs") for text in sent), 1)

    async def test_every_way_of_emptying_the_queue_clears_the_table(self):
        await self.rt.set_paused(self.program, True)
        await self.rt.submit(self.program, "one")
        await self.rt.stop(self.program)                            # stop while paused: to the transcript
        self.assertEqual(self.pending(), [])
        await self.rt.submit(self.program, "two")
        await self.rt.reset(self.program)
        self.assertEqual(self.pending(), [])
        await self.rt.submit(self.program, "three")
        await self.rt.set_kill(True)
        self.assertEqual(self.pending(), [])
        await self.rt.set_kill(False)
        await self.rt.submit(self.program, "four")
        await self.rt.program_deleted(self.program)
        self.assertEqual(self.pending(), [])

    async def test_answer_to_ask_user_is_never_queued(self):
        self.stub.script += [{"tool_calls": [S.tool_call("ask_user", {"question": "Sure?"}, "q1")]}, {"content": "ok"}]
        await self.rt.submit(self.program, "go")
        await self.status_is("waiting_user")
        self.assertEqual(self.pending(), [])
        await self.rt.submit(self.program, "yes")
        self.assertEqual(self.pending(), [])
        await self.settle()


# -- 18: routines neither overlap themselves nor hijack a run ----------------------------------

class RoutineOverlapTests(RoutineMixin, L.Base):
    async def test_due_routine_is_skipped_while_its_own_run_is_active(self):
        now = scheduler.utc_now()
        rid = self.add_routine(next_run_at=to_iso(now - timedelta(minutes=1)))
        hold = asyncio.Event()
        self.stub.script.append({"content": "Tidied.", "hold": hold})
        self.assertEqual(await self.rt.scheduler.tick(now), [rid])
        await S.wait_until(lambda: len(self.stub.requests) == 1)
        self.assertIsNotNone(self.rt.routine_busy(self.program, rid))
        self.assertIsNone(self.rt.routine_blocked(self.program))
        later = now + timedelta(minutes=6)
        self.assertEqual(await self.rt.scheduler.tick(later), [])
        row = self.routine(rid)
        self.assertEqual(row["last_status"], "skipped: busy")
        self.assertGreater(from_iso(row["next_run_at"]), later)
        self.assertEqual(from_iso(row["last_run_at"]), from_iso(to_iso(now)))       # the skip is not a run
        with self.assertRaises(RuntimeError):                   # RUN NOW cannot double-queue either
            await self.rt.run_routine(rid)
        self.assertEqual(len([m for m in S.timeline(self.db, self.program) if m["role"] == "user"]), 1)
        hold.set()
        await self.settle()
        self.assertEqual(len(self.stub.requests), 1)
        self.assertEqual(self.routine(rid)["last_status"], "ok")
        self.assertIsNone(self.rt.routine_busy(self.program, rid))

    async def test_routine_does_not_pile_up_while_the_program_waits_for_the_user(self):
        rid = self.add_routine()
        self.stub.script += [{"tool_calls": [S.tool_call("ask_user", {"question": "Sure?"}, "q1")]},
                             {"content": "Fine."}, {"content": "Tidied."}]
        await self.rt.submit(self.program, "go")
        await self.status_is("waiting_user")
        now = scheduler.utc_now()
        fired = []
        for minutes in (0, 5, 10, 15):
            self.db.x("UPDATE routines SET next_run_at=? WHERE id=?", (to_iso(now - timedelta(seconds=1)), rid))
            fired += await self.rt.scheduler.tick(now + timedelta(minutes=minutes))
        self.assertEqual(fired, [rid])
        self.assertEqual(len(self.rt._states[self.program].queue), 1)
        self.assertEqual(self.rt.status(self.program)["status"], "waiting_user")
        await self.rt.submit(self.program, "yes")
        await self.settle()
        self.assertEqual(self.hist()[2]["content"], "yes")
        self.assertEqual([r["source"] for r in self.run_rows()], ["user", "routine"])

    async def test_routine_due_during_a_user_run_waits_and_runs_as_its_own_run(self):
        rid = self.add_routine()
        hold = asyncio.Event()
        self.stub.script += [{"content": "Here is A.", "hold": hold}, {"content": "Tidied."}]
        await self.rt.submit(self.program, "give me A")
        await S.wait_until(lambda: len(self.stub.requests) == 1)
        await self.rt.run_routine(rid)
        hold.set()
        await self.settle()
        runs = self.run_rows()
        self.assertEqual([(r["source"], r["status"], r["steps"]) for r in runs], [("user", "done", 1), ("routine", "done", 1)])
        hist = self.hist()
        self.assertEqual([m["role"] for m in hist], ["user", "assistant", "user", "assistant"])
        self.assertEqual(hist[1]["content"], "Here is A.")      # the user's run ended on its own answer
        routine_message = [m for m in S.timeline(self.db, self.program) if (m["source"], m["role"]) == ("routine", "user")][0]
        self.assertEqual(routine_message["run_id"], runs[1]["id"])
        self.assertEqual(self.routine(rid)["last_status"], "ok")

    async def test_user_message_still_steers_a_routine_run(self):
        rid = self.add_routine()
        hold = asyncio.Event()
        self.stub.script += [{"content": "Tidying…", "hold": hold}, {"content": "Tidied, skipping /tmp."}]
        await self.rt.run_routine(rid)
        await S.wait_until(lambda: len(self.stub.requests) == 1)
        await self.rt.submit(self.program, "skip /tmp")
        hold.set()
        await self.settle()
        self.assertEqual([(r["source"], r["steps"]) for r in self.run_rows()], [("routine", 2)])

    async def test_stop_drops_a_queued_routine_instead_of_starting_it(self):
        rid = self.add_routine()
        hold = asyncio.Event()
        self.stub.script.append({"content": "working", "hold": hold})
        await self.rt.submit(self.program, "go")
        await S.wait_until(lambda: len(self.stub.requests) == 1)
        await self.rt.run_routine(rid)
        await self.rt.stop(self.program)
        hold.set()
        await self.settle()
        self.assertEqual(len(self.stub.requests), 1)
        self.assertEqual(self.routine(rid)["last_status"], "skipped: stopped")
        self.assertFalse(any("Scheduled routine" in str(m.get("content")) for m in self.hist()))
        self.assertIsNone(self.rt.routine_busy(self.program, rid))


class SchedulerBusyTests(unittest.IsolatedAsyncioTestCase):
    async def test_busy_routine_is_skipped_and_marked(self):
        class FakeRuntime:
            fired: list = []
            busy = "its previous run is still queued or in progress"

            def routine_blocked(self, program_id):
                return None

            def routine_busy(self, program_id, routine_id):
                return self.busy

            async def fire_routine(self, row):
                self.fired.append(row["id"])

        ctx, rt = S.make_ctx(), FakeRuntime()
        sched = Scheduler(ctx, rt)
        now = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)
        rid = ctx.db.x("INSERT INTO routines(program_id, name, schedule, prompt, enabled, next_run_at) "
                       "VALUES(1, 'r', 'every 5m', 'do it', 1, ?)", (to_iso(now - timedelta(minutes=1)),))
        self.assertEqual(await sched.tick(now), [])
        row = ctx.db.one("SELECT * FROM routines WHERE id=?", (rid,))
        self.assertEqual((row["last_status"], row["last_run_at"]), ("skipped: busy", None))
        self.assertEqual(from_iso(row["next_run_at"]), now + timedelta(minutes=5))
        rt.busy = None
        self.assertEqual(await sched.tick(now + timedelta(minutes=5)), [rid])


# -- 19: a tool call cut off by the output limit ----------------------------------------------

class TruncatedCallTests(L.Base):
    CUT = {"tool_calls": [S.tool_call("file_write", '{"path":"a","content":"xxxx', "w1")], "finish": "length"}

    async def test_model_is_told_about_the_limit_and_the_run_stops_after_three(self):
        self.stub.default = dict(self.CUT)
        await self.run_to_end("write the file")
        self.assertEqual(len(self.stub.requests), runtime_mod.MAX_TRUNCATED_STEPS)      # not max_steps (80)
        (run,) = self.run_rows()
        self.assertEqual(run["status"], "error")
        self.assertIn("cut off at the output limit (4096 tokens)", run["error"])
        hist = self.hist()
        S.assert_valid_transcript(hist)
        results = [m["content"] for m in hist if m["role"] == "tool"]
        self.assertEqual(len(results), 3)
        for text in results:
            self.assertIn("output-token limit", text)
            self.assertNotIn("valid JSON", text)
            self.assertNotIn("xxxx", text)
        self.assertEqual(hist[1]["tool_calls"][0]["function"]["arguments"], "{}")
        self.assertEqual(self.ctx.programd.calls, [])

    async def test_complete_calls_in_the_same_step_still_run_and_the_counter_resets(self):
        both = {"tool_calls": [S.tool_call("shell_exec", {"command": "ls"}, "c1"), self.CUT["tool_calls"][0]],
                "finish": "length"}
        self.stub.script += [dict(self.CUT), both, {"tool_calls": [S.tool_call("shell_exec", {"command": "pwd"}, "c2")]},
                             dict(self.CUT), dict(self.CUT), {"content": "Wrote it in parts."}]
        await self.run_to_end("write the file")
        self.assertEqual(self.run_rows()[0]["status"], "done")
        self.assertEqual([c[3]["command"] for c in self.ctx.programd.calls], ["ls", "pwd"])

    async def test_ordinary_bad_json_keeps_its_message(self):
        self.stub.script += [{"tool_calls": [S.tool_call("shell_exec", '{"command": oops}', "c1")]}, {"content": "sorry"}]
        await self.run_to_end("go")
        self.assertIn("Call the tool again with a valid JSON object.", self.hist()[2]["content"])

    async def test_text_reply_cut_off_gets_a_notice(self):
        self.stub.script.append({"content": "A long answer that stops mid", "finish": "length"})
        await self.run_to_end("explain")
        self.assertIn("cut off at the model's output limit", S.timeline(self.db, self.program)[-1]["content"])


# -- 20: no empty assistant bubbles ------------------------------------------------------------

class BlankBubbleTests(L.Base):
    def shape(self):
        return [(m["role"], m["kind"]) for m in S.timeline(self.db, self.program)]

    async def test_whitespace_before_tool_calls_creates_no_message(self):
        self.stub.script += [{"content": "\n\n", "tool_calls": [S.tool_call("shell_exec", {"command": "ls"}, "c1")]},
                             {"content": "ok"}]
        await self.run_to_end("go")
        self.assertEqual(self.shape(), [("user", "text"), ("tool", "tool_call"), ("assistant", "text")])
        self.assertEqual(len(self.ctx.events.of("message.created")), 3)
        self.assertEqual(self.ctx.events.of("message.deleted"), [])

    async def test_leading_whitespace_is_kept_with_real_text(self):
        self.stub.script.append({"content": "\n\nhello there", "piece": 2})
        await self.run_to_end("go")
        message = S.timeline(self.db, self.program)[-1]
        self.assertEqual(message["content"], "\n\nhello there")
        deltas = [e for e in self.ctx.events.of("message.delta") if e["message_id"] == message["id"]]
        self.assertEqual("".join(e["text"] for e in deltas), "\n\nhello there")

    async def test_whitespace_only_reply_leaves_just_the_notice(self):
        self.stub.script.append({"content": " \n\n "})
        await self.run_to_end("go")
        self.assertEqual(self.shape(), [("user", "text"), ("system", "notice")])

    async def test_streamed_message_that_ends_blank_is_removed(self):
        streamer = runtime_mod._Streamer(self.rt, self.program, 1, "user")
        streamer.on_delta("content", "\n")
        self.assertIsNone(streamer.mid)
        streamer.on_delta("content", "x")
        mid = streamer.mid
        self.assertIsNotNone(mid)
        self.assertIsNone(streamer.finish("", ""))
        self.assertIsNone(self.db.one("SELECT id FROM messages WHERE id=?", (mid,)))
        self.assertEqual(self.ctx.events.of("message.deleted"), [{"program_id": self.program, "message_id": mid}])


# -- 21: complete calls that reuse an index without ids ----------------------------------------

class ReusedIndexTests(unittest.TestCase):
    A = {"name": "file_read", "arguments": '{"path":"a"}'}
    B = {"name": "shell_exec", "arguments": '{"command":"b"}'}

    def assemble(self, *deltas):
        a = ToolCallAssembler()
        for delta in deltas:
            a.feed([delta])
        return [(c["name"], c["arguments"]) for c in a.result()]

    def test_no_ids_different_names(self):
        expected = [("file_read", '{"path":"a"}'), ("shell_exec", '{"command":"b"}')]
        self.assertEqual(self.assemble({"index": 0, "function": self.A}, {"index": 0, "function": self.B}), expected)
        self.assertEqual(self.assemble({"index": 0, "function": self.A}, {"index": 0, "id": "", "function": self.B}), expected)
        self.assertEqual(self.assemble({"index": 0, "id": "x", "function": self.A}, {"index": 0, "function": self.B}), expected)
        both = ToolCallAssembler()
        both.feed([{"index": 0, "function": self.A}, {"index": 0, "function": self.B}])      # one delta list
        self.assertEqual([(c["name"], c["arguments"]) for c in both.result()], expected)

    def test_same_name_twice(self):
        self.assertEqual(self.assemble({"index": 0, "function": self.A},
                                       {"index": 0, "function": {"name": "file_read", "arguments": '{"path":"b"}'}}),
                         [("file_read", '{"path":"a"}'), ("file_read", '{"path":"b"}')])

    def test_later_fragments_go_to_the_newest_call(self):
        self.assertEqual(self.assemble({"index": 0, "function": self.A},
                                       {"index": 0, "function": {"name": "shell_exec", "arguments": '{"comm'}},
                                       {"index": 0, "function": {"arguments": 'and":"b"}'}}),
                         [("file_read", '{"path":"a"}'), ("shell_exec", '{"command":"b"}')])

    def test_name_repeated_on_every_fragment_is_one_call(self):
        for call_id in (None, "x"):
            parts = [{"index": 0, "function": {"name": "file_read", "arguments": ""}},
                     {"index": 0, "function": {"name": "file_read", "arguments": '{"pa'}},
                     {"index": 0, "function": {"name": "file_read", "arguments": 'th":"a"}'}},
                     {"index": 0, "function": {"name": "file_read", "arguments": ""}}]    # trailing empty chunk
            if call_id:
                for part in parts:
                    part["id"] = call_id
            self.assertEqual(self.assemble(*parts), [("file_read", '{"path":"a"}')])

    def test_same_id_never_splits_even_when_arguments_parse(self):
        self.assertEqual(self.assemble({"index": 0, "id": "x", "function": {"name": "f", "arguments": "{}"}},
                                       {"index": 0, "id": "x", "function": {"name": "f", "arguments": ""}}),
                         [("f", "{}")])

    def test_name_in_pieces_still_joins(self):
        self.assertEqual(self.assemble({"index": 0, "function": {"name": "file_"}},
                                       {"index": 0, "function": {"name": "read", "arguments": "{}"}}),
                         [("file_read", "{}")])


# -- 22: the kill switch halts every program at once -----------------------------------------------

class KillSwitchTests(L.Base):
    async def test_a_frozen_programd_does_not_delay_the_other_programs(self):
        programs = [self.program, S.add_program(self.db, "beta"), S.add_program(self.db, "gamma")]
        cancel_delay = 0.6

        async def never(slug, call_id, args):
            await asyncio.Event().wait()

        async def slow_cancel(slug, call_id):
            self.ctx.programd.cancelled.append((slug, call_id))
            if slug == "scout":
                await asyncio.sleep(cancel_delay)           # the first program's daemon is frozen
            return True
        self.ctx.programd.handlers["shell_exec"] = never
        self.ctx.programd.cancel = slow_cancel
        self.stub.default = lambda body: {"tool_calls": [S.tool_call("shell_exec", {"command": "sleep 999"}, "c1")]}
        for program in programs:
            await self.rt.submit(program, "go")
        await S.wait_until(lambda: len(self.ctx.programd.calls) == 3)
        self.assertEqual(list(self.rt._states), programs)           # the frozen one is first in line

        started = time.monotonic()
        kill = asyncio.ensure_future(self.rt.set_kill(True))
        await asyncio.sleep(0)                                  # set_kill has run up to its first await
        for program in programs:                                        # all halted in that same tick
            state = self.rt._states[program]
            self.assertTrue(state.run_id is None or state.stop_requested)
        await S.wait_until(lambda: all(self.rt._states[b].run_id is None for b in programs[1:]), timeout=cancel_delay / 2)
        self.assertFalse(kill.done())                           # …while the frozen daemon is still being waited for
        await kill
        self.assertLess(time.monotonic() - started, cancel_delay * 2)       # together, not one after another
        self.assertEqual(sorted(self.ctx.programd.cancelled), [("beta", "c1"), ("gamma", "c1"), ("scout", "c1")])
        runs = self.db.q("SELECT status FROM runs ORDER BY id")
        self.assertEqual([r["status"] for r in runs], ["stopped"] * 3)
        self.assertEqual(len(self.stub.requests), 3)

    async def test_stop_cancels_the_model_call_before_talking_to_programd(self):
        order = []

        async def never(slug, call_id, args):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                order.append("tool wait cancelled")
                raise

        async def cancel(slug, call_id):
            order.append("programd.cancel")
            return True
        self.ctx.programd.handlers["shell_exec"] = never
        self.ctx.programd.cancel = cancel
        self.stub.script.append({"tool_calls": [S.tool_call("shell_exec", {"command": "sleep 999"}, "c1")]})
        await self.rt.submit(self.program, "go")
        await S.wait_until(lambda: self.ctx.programd.calls)
        await self.rt.stop(self.program)
        self.assertEqual(sorted(order), ["programd.cancel", "tool wait cancelled"])
        self.assertEqual(self.run_rows()[0]["status"], "stopped")
        self.assertEqual(self.cards()[0]["status"], "cancelled")

    async def test_no_step_starts_under_an_engaged_kill_switch(self):
        self.stub.script.append({"tool_calls": [S.tool_call("shell_exec", {"command": "ls"}, "c1")]})
        original = self.rt._record_assistant

        def flip(*args):
            self.rt.kill = True             # engaged without going through set_kill's stop pass
            return original(*args)
        self.rt._record_assistant = flip
        await self.rt.submit(self.program, "go")
        await S.wait_until(lambda: self.run_rows() and self.run_rows()[0]["status"] != "running")
        self.assertEqual(self.run_rows()[0]["status"], "stopped")
        self.assertEqual(self.ctx.programd.calls, [])
        S.assert_valid_transcript(self.hist())


# -- 23: reasoning-echo mode -------------------------------------------------------------------

class ReasoningModeTests(L.Base):
    def key(self, model="stub-model"):
        row = self.db.one("SELECT * FROM providers WHERE id=?", (self.pid,))
        return self.rt._model_key(ProviderConfig.from_row(row), model)

    def test_classification(self):
        def err(text, status=400):
            return LLMError("HTTP %d: %s" % (status, text), status=status, body=text)
        self.assertIsNone(reasoning_fallback(err("Unrecognized request argument supplied: reasoning_effort"), "all", {"all"}))
        self.assertIsNone(reasoning_fallback(err("model deepseek-reasoning not found"), "all", {"all"}))
        self.assertIsNone(reasoning_fallback(err("unexpected reasoning_content", 500), "all", {"all"}))
        self.assertEqual(reasoning_fallback(err("Extra inputs are not permitted: messages.2.reasoning_content"), "all", {"all"}), "run")
        self.assertEqual(reasoning_fallback(err("unknown field reasoning_content"), "run", {"all", "run"}), "none")
        self.assertIsNone(reasoning_fallback(err("unknown field reasoning_content"), "none", {"none"}))
        self.assertEqual(reasoning_fallback(err("Missing `reasoning_content` field in the assistant message"), "none", {"none"}), "run")
        self.assertEqual(reasoning_fallback(err("reasoning_content is required"), "none", {"none", "run"}), "all")
        self.assertIsNone(reasoning_fallback(err("reasoning_content is required"), "all", {"all"}))

    async def test_unrelated_400_mentioning_reasoning_changes_nothing(self):
        self.stub.script.append({"status": 400, "error": "Unrecognized request argument supplied: reasoning_effort"})
        await self.run_to_end("go")
        self.assertEqual(len(self.stub.requests), 1)             # no pointless retries
        self.assertEqual(self.run_rows()[0]["status"], "error")
        self.assertEqual(self.rt._reasoning_mode, {})

    async def test_mode_is_only_remembered_once_it_worked(self):
        self.stub.script += [
            {"reasoning": "thoughts", "tool_calls": [S.tool_call("file_list", {}, "c1")]},
            {"status": 400, "error": "messages must not include reasoning_content"},
            {"status": 400, "error": "messages must not include reasoning_content"},
            {"status": 400, "error": "messages must not include reasoning_content"},
        ]
        await self.run_to_end("go")
        self.assertEqual(self.run_rows()[0]["status"], "error")
        self.assertEqual(len(self.stub.requests), 4)             # all → run → none, each once
        self.assertEqual(self.rt._reasoning_mode, {})

    async def test_missing_reasoning_content_recovers_upward(self):
        def strict(body):
            calls = [m for m in body["messages"] if m["role"] == "assistant" and m.get("tool_calls")]
            if any("reasoning_content" not in m for m in calls):
                return {"status": 400, "error": "Missing `reasoning_content` field in the assistant message at index 2"}
            return {"reasoning": "more", "content": "Two files."} if calls else {
                "reasoning": "list first", "tool_calls": [S.tool_call("file_list", {}, "c1")]}
        self.rt._reasoning_mode[self.key()] = "none"            # e.g. pinned by another model's rules, pre-fix
        self.stub.default = strict
        await self.run_to_end("go")
        self.assertEqual(self.run_rows()[0]["status"], "done")
        self.assertEqual(self.rt._reasoning_mode[self.key()], "run")
        self.assertEqual(len(self.stub.requests), 3)

    async def test_models_on_one_provider_hold_independent_modes_and_edits_forget(self):
        other = S.add_program(self.db, "beta", model="alpha")
        self.stub.script += [
            {"reasoning": "t", "tool_calls": [S.tool_call("file_list", {}, "c1")]},
            {"status": 400, "error": "unexpected field reasoning_content"},
            {"content": "done"},
        ]
        await self.run_to_end("go")
        self.assertEqual(self.rt._reasoning_mode, {self.key(): "run"})
        self.stub.script += [{"reasoning": "t", "tool_calls": [S.tool_call("file_list", {}, "c2")]}, {"content": "done"}]
        await self.rt.submit(other, "go")
        await self.settle(other)
        self.assertEqual(self.stub.requests[-1]["model"], "alpha")
        self.assertTrue(any("reasoning_content" in m for m in self.stub.requests[-1]["messages"]))    # still "all"
        self.assertNotIn(self.key("alpha"), self.rt._reasoning_mode)
        # Changing extra_body is a different key; forget_provider drops everything for the row.
        old = self.key()
        self.db.x("UPDATE providers SET extra_body=? WHERE id=?", ('{"thinking":{"type":"enabled"}}', self.pid))
        self.assertNotEqual(self.key(), old)
        self.rt._token_ratio[old] = 2.0
        self.rt._no_stream_options.add(old[:2])
        self.rt.forget_provider(self.pid)
        self.assertEqual((self.rt._reasoning_mode, self.rt._token_ratio, self.rt._no_stream_options), ({}, {}, set()))


# -- 24: stream_options rejection is remembered across steps -----------------------------------

class StreamOptionsTests(L.Base):
    async def test_rejection_costs_one_extra_request_in_total(self):
        def old_server(body):
            if "stream_options" in body:
                return {"status": 400, "error": "Unknown parameter: stream_options"}
            if not any(m["role"] == "tool" for m in body["messages"]):
                return {"tool_calls": [S.tool_call("shell_exec", {"command": "ls"}, "c1")]}
            return {"content": "done"}
        self.stub.default = old_server
        await self.run_to_end("go")
        self.assertEqual(self.run_rows()[0]["status"], "done")
        self.assertEqual(len(self.stub.requests), 3)             # 400, step 1, step 2 — not 4
        await self.run_to_end("again")
        self.assertEqual(len(self.stub.requests), 4)
        # A provider row pointed at another server starts afresh.
        self.assertEqual(len(self.rt._no_stream_options), 1)
        self.assertEqual(next(iter(self.rt._no_stream_options)), (self.pid, self.stub.base_url))


# -- 25: cron across DST changes ---------------------------------------------------------------

def Z(*parts):
    return datetime(*parts, tzinfo=timezone.utc)


@unittest.skipUnless(hasattr(time, "tzset"), "needs time.tzset")
class CronDstTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tz = os.environ.get("TZ")
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        if datetime(2026, 7, 1, 12).astimezone().utcoffset() != timedelta(hours=-4):
            self.tearDown()
            self.skipTest("no tz database")

    def tearDown(self):
        if self._tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self._tz
        time.tzset()

    def test_repeated_hour_is_not_skipped(self):            # clocks go back at 06:00Z on 2026-11-01
        self.assertEqual(next_run("0 * * * *", Z(2026, 11, 1, 5, 0)), Z(2026, 11, 1, 6, 0))
        self.assertEqual(next_run("*/15 * * * *", Z(2026, 11, 1, 5, 45)), Z(2026, 11, 1, 6, 0))
        moment, seen = Z(2026, 11, 1, 4, 0), []
        while moment < Z(2026, 11, 1, 8, 0):
            moment = next_run("*/15 * * * *", moment)
            seen.append(moment)
        self.assertEqual(seen, [Z(2026, 11, 1, 4, 15) + timedelta(minutes=15 * i) for i in range(len(seen))])

    def test_never_in_the_past_inside_the_repeated_hour(self):
        self.assertEqual(next_run("30 1 * * *", Z(2026, 11, 1, 6, 10)), Z(2026, 11, 1, 6, 30))      # 01:30 EST
        self.assertEqual(next_run("*/15 * * * *", Z(2026, 11, 1, 6, 0)), Z(2026, 11, 1, 6, 15))
        self.assertEqual(next_run("30 1 * * *", Z(2026, 11, 1, 6, 30)), Z(2026, 11, 2, 6, 30))
        # Documented: a fixed time inside the repeated hour fires in both passes that night.
        self.assertEqual(next_run("30 1 * * *", Z(2026, 11, 1, 5, 0)), Z(2026, 11, 1, 5, 30))
        self.assertEqual(next_run("30 1 * * *", Z(2026, 11, 1, 5, 30)), Z(2026, 11, 1, 6, 30))
        for minute in range(0, 181, 7):
            after = Z(2026, 11, 1, 4, 0) + timedelta(minutes=minute)
            for text in ("* * * * *", "*/15 * * * *", "30 1 * * *", "0 2 * * *", "59 0 * * *"):
                self.assertGreater(next_run(text, after), after)

    def test_spring_forward_shifts_past_the_gap_once(self):     # 02:00 EST -> 03:00 EDT at 07:00Z on 2026-03-08
        self.assertEqual(next_run("30 2 * * *", Z(2026, 3, 8, 6, 0)), Z(2026, 3, 8, 7, 30))
        self.assertEqual(next_run("30 2 * * *", Z(2026, 3, 8, 7, 30)), Z(2026, 3, 9, 6, 30))
        self.assertEqual(next_run("30 2,3 * * *", Z(2026, 3, 8, 6, 0)), Z(2026, 3, 8, 7, 30))
        self.assertEqual(next_run("30 2,3 * * *", Z(2026, 3, 8, 7, 30)), Z(2026, 3, 9, 6, 30))
        self.assertEqual(next_run("0 9 * * *", Z(2026, 3, 8, 6, 0)), Z(2026, 3, 8, 13, 0))
        self.assertEqual(next_run("0 0 29 2 *", Z(2026, 3, 8, 6, 0)), Z(2028, 2, 29, 5, 0))

    async def test_routine_planned_inside_the_repeated_hour_does_not_fire_in_a_loop(self):
        class FakeRuntime:
            fired: list = []

            def routine_blocked(self, program_id):
                return None

            async def fire_routine(self, row):
                self.fired.append(row["id"])

        ctx, rt = S.make_ctx(), FakeRuntime()
        sched = Scheduler(ctx, rt)
        rid = ctx.db.x("INSERT INTO routines(program_id, name, schedule, prompt, enabled) VALUES(1, 'r', '*/15 * * * *', 'x', 1)")
        now = Z(2026, 11, 1, 6, 10)
        fired = []
        for tick in range(15):                                  # 5 minutes of 20-second polls
            fired += await sched.tick(now + timedelta(seconds=20 * tick))
        self.assertEqual(fired, [])
        self.assertEqual(from_iso(ctx.db.one("SELECT next_run_at FROM routines WHERE id=?", (rid,))["next_run_at"]),
                         Z(2026, 11, 1, 6, 15))
        self.assertEqual(await sched.tick(Z(2026, 11, 1, 6, 15, 5)), [rid])
        self.assertEqual(await sched.tick(Z(2026, 11, 1, 6, 15, 25)), [])


if __name__ == "__main__":
    unittest.main()
