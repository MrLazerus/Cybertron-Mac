"""runtime.py end to end against a stub LLM and fake programd: runs, steering, stop, approvals,
control lock, reasoning round trip, compaction, crash recovery, pause, kill, vision, routines."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_runtime_support as S  # noqa: E402

from cybertron import compact, runtime as runtime_mod  # noqa: E402
from cybertron.runtime import KillSwitchError, Runtime  # noqa: E402

# A real (1x1) PNG: what is not a whole picture is never sent to a model (see test_pictures.py).
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="


class Base(unittest.IsolatedAsyncioTestCase):
    provider_over: dict = {}
    program_over: dict = {}

    async def asyncSetUp(self):
        self.stub = await S.StubLLM().start()
        self.addAsyncCleanup(self.stub.close)
        self.ctx = S.make_ctx()
        self.db = self.ctx.db
        self.pid = S.add_provider(self.db, self.stub.base_url, **self.provider_over)
        self.program = S.add_program(self.db, **self.program_over)
        await self.boot()

    async def boot(self):
        self.rt = Runtime(self.ctx)
        self.rt.llm_backoff = 0.01
        self.ctx.runtime = self.rt
        await self.rt.start()
        self.addAsyncCleanup(self.rt.close)

    async def settle(self, program=None, timeout=8.0):
        program = program or self.program

        def quiet():
            state = self.rt._states.get(program)
            return (state is not None and state.run_id is None and not state.queue
                    and (state.worker is None or state.worker.done()))
        await S.wait_until(quiet, timeout)

    async def status_is(self, status, program=None):
        await S.wait_until(lambda: self.rt.status(program or self.program)["status"] == status)

    async def run_to_end(self, text="go"):
        message = await self.rt.submit(self.program, text)
        await self.settle()
        return message

    def hist(self):
        return S.history(self.db, self.program)

    def cards(self):
        return [m["tool"] for m in S.timeline(self.db, self.program) if m["kind"] == "tool_call"]

    def run_rows(self):
        return self.db.q("SELECT * FROM runs WHERE program_id=? ORDER BY id", (self.program,))

    def tool_results(self, request):
        return [m["content"] for m in request["messages"] if m["role"] == "tool"]


class FullRunTests(Base):
    async def test_run_with_tool_calls(self):
        self.stub.script += [
            {"content": "Let me look.", "tool_calls": [S.tool_call("shell_exec", {"command": "echo hi"}, "c1"),
                                                       S.tool_call("file_read", {"path": "/etc/hosts"}, "c2")]},
            {"content": "All done: it says hi."},
        ]
        self.ctx.programd.handlers["shell_exec"] = {"ok": True, "text": "exit code 0\nhi", "images": [], "meta": {}}
        message = await self.run_to_end("say hi")
        self.assertEqual((message["role"], message["kind"], message["content"], message["source"]),
                         ("user", "text", "say hi", "user"))

        # programd saw both calls, in order, with the right timeouts.
        self.assertEqual([(c[0], c[1], c[2], c[3]) for c in self.ctx.programd.calls],
                         [("scout", "c1", "shell_exec", {"command": "echo hi"}),
                          ("scout", "c2", "file_read", {"path": "/etc/hosts"})])
        self.assertEqual([c[4] for c in self.ctx.programd.calls], [135, 180])

        # LLM transcript.
        hist = self.hist()
        S.assert_valid_transcript(hist)
        self.assertEqual([m["role"] for m in hist], ["user", "assistant", "tool", "tool", "assistant"])
        self.assertEqual(hist[2]["content"], "exit code 0\nhi")
        self.assertEqual(hist[-1]["content"], "All done: it says hi.")

        # Requests: system prompt first, all tools offered, second call carries the results.
        first, second = self.stub.requests
        self.assertEqual(first["messages"][0]["role"], "system")
        self.assertIn("You are **Scout**", first["messages"][0]["content"])
        names = {t["function"]["name"] for t in first["tools"]}
        self.assertTrue({"shell_exec", "browser_click", "desktop_screenshot", "brain_read", "brain_search",
                         "memory_write", "ask_user", "request_human"} <= names)
        self.assertEqual(first["model"], "stub-model")
        self.assertTrue(first["stream"])
        self.assertEqual(self.tool_results(second), ["exit code 0\nhi", hist[3]["content"]])
        self.assertFalse(any(k.startswith("_") for m in second["messages"] for k in m))

        # UI timeline.
        tl = S.timeline(self.db, self.program)
        self.assertEqual([(m["role"], m["kind"]) for m in tl],
                         [("user", "text"), ("assistant", "text"), ("tool", "tool_call"), ("tool", "tool_call"),
                          ("assistant", "text")])
        self.assertEqual(tl[1]["content"], "Let me look.")
        self.assertEqual(tl[2]["tool"]["status"], "ok")
        self.assertEqual(tl[2]["tool"]["result"], "exit code 0\nhi")
        self.assertEqual((tl[2]["tool"]["call_id"], tl[2]["tool"]["name"], tl[2]["tool"]["args"]),
                         ("c1", "shell_exec", {"command": "echo hi"}))
        self.assertTrue(all(m["run_id"] == self.run_rows()[0]["id"] for m in tl))

        # Run bookkeeping, audit, events.
        (run,) = self.run_rows()
        self.assertEqual((run["status"], run["steps"], run["prompt_tokens"], run["completion_tokens"], run["source"]),
                         ("done", 2, 22, 14, "user"))
        self.assertIsNotNone(run["ended_at"])
        self.assertIn("tool.shell_exec", self.ctx.audit.actions())
        self.assertIn(("program:scout", "tool.file_read"), [(a, b) for a, b, _ in self.ctx.audit.entries])
        created = self.ctx.events.of("message.created")
        self.assertEqual([e["message"]["id"] for e in created], [m["id"] for m in tl])
        stream_id = tl[1]["id"]
        self.assertTrue(next(e for e in created if e["message"]["id"] == stream_id)["message"]["streaming"])
        deltas = [e for e in self.ctx.events.of("message.delta") if e["message_id"] == stream_id]
        self.assertEqual("".join(e["text"] for e in deltas), "Let me look.")
        self.assertTrue(all(e["field"] == "content" and e["program_id"] == self.program for e in deltas))
        final = [e["message"] for e in self.ctx.events.of("message.updated") if e["message"]["id"] == stream_id][-1]
        self.assertEqual((final["content"], final["streaming"]), ("Let me look.", False))
        running = [e["message"]["tool"]["status"] for e in created if e["message"]["kind"] == "tool_call"]
        self.assertEqual(running, ["running", "running"])
        statuses = self.ctx.programs.statuses(self.program)
        self.assertEqual(statuses[-1], "idle")
        self.assertIn("working", statuses)
        details = [s["status_detail"] for _, s in self.ctx.programs.published]
        self.assertIn("shell_exec: echo hi", details)
        self.assertEqual(self.rt.status(self.program), {"status": "idle", "status_detail": "", "control": "program"})
        self.assertIsNotNone(self.db.one("SELECT last_activity_at FROM programs WHERE id=?", (self.program,))["last_activity_at"])

    async def test_delta_events_are_throttled(self):
        text = "word " * 400
        self.stub.script.append({"content": text, "piece": 1})
        await self.run_to_end()
        deltas = self.ctx.events.of("message.delta")
        self.assertEqual("".join(e["text"] for e in deltas), text)
        self.assertLess(len(deltas), len(text) // 10)

    async def test_long_result_is_truncated_for_ui_only(self):
        big = "A" * 20000
        self.ctx.programd.handlers["shell_exec"] = {"ok": False, "text": big, "images": []}
        self.stub.script.append({"tool_calls": [S.tool_call("shell_exec", {"command": "x", "timeout_s": 9999})]})
        await self.run_to_end()
        (card,) = self.cards()
        self.assertEqual(card["status"], "error")
        self.assertLessEqual(len(card["result"]), runtime_mod.RESULT_UI_CHARS + 100)
        self.assertEqual(self.hist()[2]["content"], big)
        self.assertEqual(self.ctx.programd.calls[0][4], 1815)       # timeout_s clamped to 1800 (+15)

    async def test_unknown_tool_and_bad_json_arguments(self):
        self.stub.script += [
            {"tool_calls": [S.tool_call("teleport", {}, "c1"), S.tool_call("shell_exec", '{"command": "ls', "c2"),
                            S.tool_call("file_read", "[1, 2]", "c3")]},
            {"content": "recovered"},
        ]
        await self.run_to_end()
        self.assertEqual(self.ctx.programd.calls, [])
        hist = self.hist()
        S.assert_valid_transcript(hist)
        self.assertIn("Unknown tool 'teleport'", hist[2]["content"])
        self.assertIn("not valid JSON", hist[3]["content"])
        self.assertIn("must be a JSON object", hist[4]["content"])
        # What is replayed to the provider is valid JSON even though the model's was not.
        for call in self.stub.requests[1]["messages"][2]["tool_calls"]:
            json.loads(call["function"]["arguments"])
        self.assertEqual([c["status"] for c in self.cards()], ["error", "error", "error"])
        self.assertEqual(self.run_rows()[0]["status"], "done")
        self.assertEqual(self.hist()[-1]["content"], "recovered")

    async def test_programd_exception_becomes_error_result(self):
        def explode(slug, call_id, args):
            raise ConnectionError("socket gone")
        self.ctx.programd.handlers["file_list"] = explode
        self.stub.script.append({"tool_calls": [S.tool_call("file_list", {})]})
        await self.run_to_end()
        self.assertIn("socket gone", self.hist()[2]["content"])
        self.assertEqual(self.cards()[0]["status"], "error")
        self.assertEqual(self.run_rows()[0]["status"], "done")

    async def test_llm_failure_sets_error_status_then_recovers(self):
        self.stub.script += [{"status": 401, "error": "invalid key"}]
        await self.run_to_end()
        status = self.rt.status(self.program)
        self.assertEqual(status["status"], "error")
        self.assertIn("invalid key", status["status_detail"])
        tl = S.timeline(self.db, self.program)
        self.assertEqual((tl[-1]["role"], tl[-1]["kind"]), ("system", "error"))
        self.assertIn("invalid key", tl[-1]["content"])
        self.assertEqual(self.run_rows()[0]["status"], "error")
        await self.run_to_end("again")
        self.assertEqual(self.rt.status(self.program)["status"], "idle")
        # Both user messages reach the model as one valid turn.
        self.assertIn("go", self.stub.requests[-1]["messages"][1]["content"])
        self.assertIn("again", self.stub.requests[-1]["messages"][1]["content"])

    async def test_no_provider_configured(self):
        self.db.x("DELETE FROM providers")
        await self.run_to_end()
        self.assertEqual(self.rt.status(self.program)["status"], "error")
        self.assertIn("No LLM provider", S.timeline(self.db, self.program)[-1]["content"])

    async def test_program_model_override_and_submit_validation(self):
        self.db.x("UPDATE programs SET model='special' WHERE id=?", (self.program,))
        await self.run_to_end()
        self.assertEqual(self.stub.requests[0]["model"], "special")
        with self.assertRaises(ValueError):
            await self.rt.submit(self.program, "   ")
        with self.assertRaises(LookupError):
            await self.rt.submit(999, "hello")

    async def test_max_steps(self):
        self.db.x("UPDATE programs SET max_steps=2 WHERE id=?", (self.program,))
        self.stub.default = {"tool_calls": [S.tool_call("file_list", {})]}
        await self.run_to_end()
        self.assertEqual(len(self.stub.requests), 2)
        self.assertEqual(self.run_rows()[0]["status"], "max_steps")
        notice = S.timeline(self.db, self.program)[-1]
        self.assertEqual(notice["kind"], "notice")
        self.assertIn("step limit (2", notice["content"])
        S.assert_valid_transcript(self.hist())
        self.assertEqual(self.rt.status(self.program)["status"], "idle")

    async def test_two_programs_run_concurrently(self):
        other = S.add_program(self.db, "rover")
        hold = asyncio.Event()
        self.stub.script += [{"content": "one", "hold": hold}, {"content": "two", "hold": hold}]
        await self.rt.submit(self.program, "a")
        await self.rt.submit(other, "b")
        await S.wait_until(lambda: len(self.stub.requests) == 2)
        self.assertEqual((self.rt.status(self.program)["status"], self.rt.status(other)["status"]), ("working", "working"))
        hold.set()
        await self.settle()
        await self.settle(other)
        self.assertEqual(len(S.history(self.db, other)), 2)

    async def test_server_tools_in_the_loop(self):
        self.ctx.brain.put(self.program, "Runbook.md", "# Deploy\nUse the blue button.")
        self.stub.script += [
            {"tool_calls": [S.tool_call("brain_read", {"name": "runbook"}, "c1"),
                            S.tool_call("memory_write", {"content": "User prefers blue."}, "c2"),
                            S.tool_call("brain_search", {"query": "blue"}, "c3")]},
            {"content": "ok"},
        ]
        await self.run_to_end()
        results = self.tool_results(self.stub.requests[1])
        self.assertIn("Use the blue button.", results[0])
        self.assertIn("Saved.", results[1])
        self.assertIn("MEMORY.md:1: User prefers blue.", results[2])
        self.assertEqual(self.ctx.brain.read(self.program, "MEMORY.md"), "User prefers blue.\n")
        self.assertEqual(self.ctx.programd.calls, [])
        self.assertEqual(self.ctx.events.of("brain.updated"), [{"program_id": self.program}])


class SteeringTests(Base):
    async def test_message_during_tool_phase_is_injected_before_next_call(self):
        hold = asyncio.Event()
        self.stub.script += [
            {"content": "Starting.", "tool_calls": [S.tool_call("shell_exec", {"command": "sleep 1"}, "c1")], "hold": hold},
            {"content": "Switched to plan B."},
        ]
        await self.rt.submit(self.program, "do plan A")
        await S.wait_until(lambda: len(self.stub.requests) == 1)
        steer = await self.rt.submit(self.program, "actually do plan B")
        self.assertEqual(len(self.run_rows()), 1)
        hold.set()
        await self.settle()
        self.assertEqual(len(self.run_rows()), 1)
        self.assertEqual(len(self.stub.requests), 2)
        second = self.stub.requests[1]["messages"]
        self.assertEqual([m["role"] for m in second], ["system", "user", "assistant", "tool", "user"])
        self.assertEqual(second[-1]["content"], "actually do plan B")
        S.assert_valid_transcript(self.hist())
        row = self.db.one("SELECT run_id FROM messages WHERE id=?", (steer["id"],))
        self.assertEqual(row["run_id"], self.run_rows()[0]["id"])

    async def test_message_during_final_answer_continues_the_same_run(self):
        hold = asyncio.Event()
        self.stub.script += [{"content": "Here is A.", "hold": hold}, {"content": "And here is B."}]
        await self.rt.submit(self.program, "give me A")
        await S.wait_until(lambda: len(self.stub.requests) == 1)
        await self.rt.submit(self.program, "and B")
        hold.set()
        await self.settle()
        self.assertEqual(len(self.run_rows()), 1)
        self.assertEqual([m["role"] for m in self.hist()], ["user", "assistant", "user", "assistant"])
        self.assertEqual(self.run_rows()[0]["steps"], 2)

    async def test_ask_user_waits_and_answer_becomes_tool_result(self):
        self.stub.script += [{"tool_calls": [S.tool_call("ask_user", {"question": "Which colour?"}, "q1")]},
                             {"content": "Blue it is."}]
        await self.rt.submit(self.program, "paint it")
        await self.status_is("waiting_user")
        self.assertEqual(self.rt.status(self.program)["status_detail"], "Which colour?")
        question = S.timeline(self.db, self.program)[-1]
        self.assertEqual((question["role"], question["kind"], question["content"]),
                         ("assistant", "question", "Which colour?"))
        self.assertEqual(len(self.stub.requests), 1)
        answer = await self.rt.submit(self.program, "blue")
        self.assertEqual(answer["content"], "blue")
        await self.settle()
        hist = self.hist()
        self.assertEqual([m["role"] for m in hist], ["user", "assistant", "tool", "assistant"])
        self.assertEqual((hist[2]["tool_call_id"], hist[2]["content"]), ("q1", "blue"))
        self.assertEqual(self.tool_results(self.stub.requests[1]), ["blue"])
        self.assertEqual(len(self.run_rows()), 1)

    async def test_request_human_resumes_when_control_returns(self):
        self.stub.script += [{"tool_calls": [S.tool_call("request_human", {"reason": "Enter the 2FA code"}, "h1")]},
                             {"tool_calls": [S.tool_call("browser_snapshot", {}, "s1")]},
                             {"content": "Signed in."}]
        await self.rt.submit(self.program, "log in")
        await self.status_is("waiting_user")
        self.assertIn("Enter the 2FA code", self.rt.status(self.program)["status_detail"])
        self.assertIn("Enter the 2FA code", S.timeline(self.db, self.program)[-1]["content"])
        await self.rt.set_control(self.program, "user")
        self.assertEqual(self.rt.status(self.program)["control"], "user")
        await asyncio.sleep(0.05)
        self.assertEqual(len(self.stub.requests), 1)             # still waiting
        await self.rt.set_control(self.program, "program")
        await self.settle()
        self.assertIn("handed control back", self.hist()[2]["content"])
        self.assertEqual(self.ctx.programd.names(), ["browser_snapshot"])
        self.assertFalse(self.hist()[4]["content"].startswith("Note: a human"))   # already told once
        self.assertEqual(self.hist()[-1]["content"], "Signed in.")

    async def test_request_human_can_be_answered_in_chat(self):
        self.stub.script += [{"tool_calls": [S.tool_call("request_human", {"reason": "Solve the CAPTCHA"})]},
                             {"content": "Skipping."}]
        await self.rt.submit(self.program, "go")
        await self.status_is("waiting_user")
        await self.rt.submit(self.program, "skip that site")
        await self.settle()
        self.assertEqual(self.hist()[2]["content"], "The user replied instead of taking control: skip that site")


class StopTests(Base):
    async def test_stop_mid_tool(self):
        never = asyncio.Event()

        async def hang(slug, call_id, args):
            await never.wait()

        self.ctx.programd.handlers["shell_exec"] = hang
        self.stub.script += [{"content": "Running it.",
                              "tool_calls": [S.tool_call("shell_exec", {"command": "sleep 999"}, "c1"),
                                             S.tool_call("file_read", {"path": "/x"}, "c2")]}]
        await self.rt.submit(self.program, "go")
        await S.wait_until(lambda: self.ctx.programd.calls)
        self.assertEqual(self.rt.status(self.program)["status"], "working")
        await self.rt.stop(self.program)

        self.assertEqual(self.ctx.programd.cancelled, [("scout", "c1")])
        self.assertEqual(self.ctx.programd.names(), ["shell_exec"])          # c2 never started
        self.assertEqual(self.rt.status(self.program)["status"], "idle")
        hist = self.hist()
        S.assert_valid_transcript(hist)
        self.assertEqual([m["role"] for m in hist], ["user", "assistant", "tool", "tool"])
        self.assertTrue(all("Cancelled" in m["content"] for m in hist[2:]))
        (card,) = self.cards()
        self.assertEqual(card["status"], "cancelled")
        self.assertEqual(self.run_rows()[0]["status"], "stopped")
        self.assertEqual(S.timeline(self.db, self.program)[-1]["content"], "Stopped by the user.")
        self.assertEqual(len(self.stub.requests), 1)

        # The next run sends a transcript the provider will accept.
        await self.run_to_end("carry on")
        S.assert_valid_transcript(self.stub.requests[-1]["messages"][1:])
        self.assertEqual(self.run_rows()[-1]["status"], "done")

    async def test_stop_mid_stream_keeps_partial_text(self):
        hold = asyncio.Event()
        self.stub.script.append({"content": "This is a long answer that will be cut off", "hold": hold, "piece": 4})
        await self.rt.submit(self.program, "go")
        await S.wait_until(lambda: self.ctx.events.of("message.delta"))
        await self.rt.stop(self.program)
        hold.set()
        self.assertEqual(self.rt.status(self.program)["status"], "idle")
        tl = S.timeline(self.db, self.program)
        partial = tl[1]["content"]
        self.assertTrue(partial and "This is a long answer that will be cut off".startswith(partial))
        self.assertEqual(self.hist()[-1], {"role": "assistant", "content": partial.strip()})
        final = [e["message"] for e in self.ctx.events.of("message.updated") if e["message"]["id"] == tl[1]["id"]][-1]
        self.assertFalse(final["streaming"])
        self.assertEqual(self.run_rows()[0]["status"], "stopped")

    async def test_stop_keeps_unconsumed_steering_in_transcript(self):
        never = asyncio.Event()

        async def hang(slug, call_id, args):
            await never.wait()

        self.ctx.programd.handlers["shell_exec"] = hang
        self.stub.script.append({"tool_calls": [S.tool_call("shell_exec", {"command": "x"})]})
        await self.rt.submit(self.program, "go")
        await S.wait_until(lambda: self.ctx.programd.calls)
        await self.rt.submit(self.program, "wait, one more thing")
        await self.rt.stop(self.program)
        await self.settle()
        self.assertEqual(len(self.run_rows()), 1)                 # the queued message did not start a new run
        hist = self.hist()
        S.assert_valid_transcript(hist)
        self.assertEqual(hist[-1], {"role": "user", "content": "wait, one more thing"})

    async def test_stop_when_idle_is_harmless(self):
        await self.rt.stop(self.program)
        await self.rt.stop(12345)
        await self.run_to_end()
        await self.rt.stop(self.program)
        self.assertEqual(self.run_rows()[0]["status"], "done")

    async def test_reset_clears_conversation(self):
        self.stub.script.append({"tool_calls": [S.tool_call("file_list", {})]})
        await self.run_to_end()
        self.ctx.brain.put(self.program, "IDENTITY.md", "I am Scout.", mode="always")
        await self.rt.reset(self.program)
        self.assertEqual(self.hist(), [])
        self.assertEqual(S.timeline(self.db, self.program), [])
        self.assertEqual(self.ctx.brain.read(self.program, "IDENTITY.md"), "I am Scout.")
        await self.run_to_end("fresh")
        self.assertEqual([m["role"] for m in self.stub.requests[-1]["messages"]], ["system", "user"])

    async def test_program_deleted_mid_run(self):
        hold = asyncio.Event()
        self.stub.script.append({"content": "x", "hold": hold})
        await self.rt.submit(self.program, "go")
        await S.wait_until(lambda: self.stub.requests)
        await self.rt.program_deleted(self.program)
        hold.set()
        for table in ("messages", "history", "runs", "approvals"):
            self.assertEqual(self.db.q("SELECT * FROM %s WHERE program_id=?" % table, (self.program,)), [], table)
        self.assertNotIn(self.program, self.rt._states)


class ApprovalTests(Base):
    program_over = {"approval_mode": "ask"}

    async def pending(self):
        await self.status_is("waiting_approval")
        (row,) = self.db.q("SELECT * FROM approvals WHERE status='pending'")
        return row

    async def test_approve(self):
        self.stub.script += [{"tool_calls": [S.tool_call("shell_exec", {"command": "rm -rf build"}, "c1")]},
                             {"content": "Cleaned."}]
        await self.rt.submit(self.program, "clean up")
        row = await self.pending()
        self.assertEqual((row["tool"], json.loads(row["args"]), row["program_id"]),
                         ("shell_exec", {"command": "rm -rf build"}, self.program))
        (card,) = self.cards()
        self.assertEqual((card["status"], card["approval_id"]), ("awaiting_approval", row["id"]))
        (created,) = self.ctx.events.of("approval.created")
        self.assertEqual((created["approval"]["id"], created["approval"]["status"], created["approval"]["message_id"]),
                         (row["id"], "pending", row["message_id"]))
        self.assertEqual(self.ctx.programd.calls, [])
        self.assertIn("rm -rf build", self.rt.status(self.program)["status_detail"])

        approval = await self.rt.resolve_approval(row["id"], "approve")
        self.assertEqual(approval["status"], "approved")
        await self.settle()
        self.assertEqual(self.ctx.programd.names(), ["shell_exec"])
        self.assertEqual(self.cards()[0]["status"], "ok")
        self.assertEqual(self.db.one("SELECT status FROM approvals WHERE id=?", (row["id"],))["status"], "approved")
        self.assertEqual(self.ctx.events.of("approval.resolved")[0]["approval"]["status"], "approved")
        self.assertIn("approval.approve", self.ctx.audit.actions())
        self.assertEqual(json.loads(self.db.one("SELECT allowed_tools FROM programs WHERE id=?", (self.program,))["allowed_tools"]), [])
        with self.assertRaises(RuntimeError):
            await self.rt.resolve_approval(row["id"], "approve")
        with self.assertRaises(LookupError):
            await self.rt.resolve_approval(9999, "approve")
        with self.assertRaises(ValueError):
            await self.rt.resolve_approval(row["id"], "maybe")

    async def test_deny_continues_the_run(self):
        self.stub.script += [{"tool_calls": [S.tool_call("file_write", {"path": "/etc/x", "content": "y"}, "c1")]},
                             {"content": "Understood, I will not write it."}]
        await self.rt.submit(self.program, "write it")
        row = await self.pending()
        await self.rt.resolve_approval(row["id"], "deny")
        await self.settle()
        self.assertEqual(self.ctx.programd.calls, [])
        self.assertEqual(self.tool_results(self.stub.requests[1]), ["Denied by the user."])
        (card,) = self.cards()
        self.assertEqual((card["status"], card["result"]), ("denied", "Denied by the user."))
        self.assertEqual(self.run_rows()[0]["status"], "done")
        self.assertEqual(self.hist()[-1]["content"], "Understood, I will not write it.")
        self.assertIn("approval.deny", self.ctx.audit.actions())

    async def test_always_allow_skips_later_approvals(self):
        self.stub.script += [{"tool_calls": [S.tool_call("shell_exec", {"command": "one"}, "c1")]},
                             {"tool_calls": [S.tool_call("shell_exec", {"command": "two"}, "c2")]},
                             {"content": "done"}]
        await self.rt.submit(self.program, "go")
        row = await self.pending()
        await self.rt.resolve_approval(row["id"], "approve", always=True)
        await self.settle()
        self.assertEqual([c[3]["command"] for c in self.ctx.programd.calls], ["one", "two"])
        self.assertEqual(len(self.db.q("SELECT id FROM approvals")), 1)
        self.assertEqual(json.loads(self.db.one("SELECT allowed_tools FROM programs WHERE id=?", (self.program,))["allowed_tools"]),
                         ["shell_exec"])

    async def test_read_and_exempt_tools_need_no_approval(self):
        calls = [S.tool_call(name, args, "c%d" % i) for i, (name, args) in enumerate([
            ("file_read", {"path": "/x"}), ("file_list", {}), ("browser_snapshot", {}), ("browser_wait", {"seconds": 1}),
            ("desktop_screenshot", {}), ("browser_scroll", {"direction": "down"}), ("desktop_windows", {}),
            ("desktop_windows", {"action": "list"}), ("brain_search", {"query": "x"})])]
        self.stub.script += [{"tool_calls": calls}, {"content": "done"}]
        await self.run_to_end()
        self.assertEqual(self.db.q("SELECT id FROM approvals"), [])
        self.assertEqual(len(self.ctx.programd.calls), 8)

    async def test_memory_write_asks_in_ask_mode(self):
        """MEMORY.md goes into every later prompt: changing it is a write like any other."""
        program = {"approval_mode": "ask", "allowed_tools": "[]"}
        self.assertTrue(runtime_mod.needs_approval(program, "memory_write", {"content": "x"}))
        self.assertFalse(runtime_mod.needs_approval(dict(program, approval_mode="auto"), "memory_write", {"content": "x"}))
        self.assertFalse(runtime_mod.needs_approval(dict(program, allowed_tools='["memory_write"]'), "memory_write", {}))
        for name in ("brain_read", "brain_search"):
            self.assertFalse(runtime_mod.needs_approval(program, name, {}), name)
        self.stub.script += [{"tool_calls": [S.tool_call("memory_write", {"content": "remember this"}, "c1")]},
                             {"content": "done"}]
        await self.rt.submit(self.program, "go")
        row = await self.pending()
        self.assertEqual(row["tool"], "memory_write")
        await self.rt.resolve_approval(row["id"], "deny")
        await self.settle()
        self.assertEqual(self.cards()[0]["status"], "denied")

    async def test_screen_and_window_close_need_approval(self):
        for name, args in (("browser_click", {"ref": 3}), ("desktop_windows", {"action": "close", "id": "0x1"}),
                           ("browser_navigate", {"url": "https://example.com"})):
            program = {"approval_mode": "ask", "allowed_tools": "[]"}
            self.assertTrue(runtime_mod.needs_approval(program, name, args), name)
            self.assertFalse(runtime_mod.needs_approval(dict(program, approval_mode="auto"), name, args))
            self.assertFalse(runtime_mod.needs_approval(dict(program, allowed_tools=json.dumps([name])), name, args))

    async def test_stop_while_waiting_expires_the_approval(self):
        self.stub.script += [{"tool_calls": [S.tool_call("shell_exec", {"command": "x"}, "c1")]}]
        await self.rt.submit(self.program, "go")
        row = await self.pending()
        await self.rt.stop(self.program)
        self.assertEqual(self.db.one("SELECT status FROM approvals WHERE id=?", (row["id"],))["status"], "expired")
        self.assertEqual(self.ctx.events.of("approval.resolved")[-1]["approval"]["status"], "expired")
        self.assertEqual(self.cards()[0]["status"], "cancelled")
        S.assert_valid_transcript(self.hist())
        self.assertEqual(self.rt.status(self.program)["status"], "idle")
        with self.assertRaises(RuntimeError):
            await self.rt.resolve_approval(row["id"], "approve")
        self.assertEqual(self.ctx.programd.calls, [])


class ControlTests(Base):
    async def test_screen_tools_refused_while_user_has_control(self):
        await self.rt.set_control(self.program, "user")
        self.assertEqual(self.rt.status(self.program)["control"], "user")
        self.stub.script += [{"tool_calls": [S.tool_call("browser_click", {"ref": 4}, "c1"),
                                             S.tool_call("desktop_type", {"text": "hi"}, "c2"),
                                             S.tool_call("shell_exec", {"command": "ls"}, "c3")]},
                             {"content": "waiting for you"}]
        await self.run_to_end()
        self.assertEqual(self.ctx.programd.names(), ["shell_exec"])       # shell still works
        results = self.tool_results(self.stub.requests[1])
        self.assertTrue(results[0].startswith("A human has control of the desktop"))
        self.assertTrue(results[1].startswith("A human has control of the desktop"))
        self.assertIn("shell_exec ok", results[2])
        self.assertEqual([c["status"] for c in self.cards()], ["error", "error", "ok"])
        self.assertIn("user has taken control", self.stub.requests[0]["messages"][0]["content"])

        await self.rt.set_control(self.program, "program")
        self.stub.script += [{"tool_calls": [S.tool_call("shell_exec", {"command": "pwd"}, "d0"),
                                             S.tool_call("browser_snapshot", {}, "d1"),
                                             S.tool_call("browser_snapshot", {}, "d2")]},
                             {"content": "back at it"}]
        await self.run_to_end("continue")
        results = self.tool_results(self.stub.requests[-1])[-3:]
        self.assertFalse(results[0].startswith("Note:"))               # shell result is not a screen result
        self.assertTrue(results[1].startswith("Note: a human just used the desktop; re-inspect it"))
        self.assertIn("browser_snapshot ok", results[1])
        self.assertFalse(results[2].startswith("Note:"))               # only the first one
        with self.assertRaises(ValueError):
            await self.rt.set_control(self.program, "nobody")

    async def test_control_taken_while_awaiting_approval(self):
        self.db.x("UPDATE programs SET approval_mode='ask' WHERE id=?", (self.program,))
        self.stub.script += [{"tool_calls": [S.tool_call("browser_click", {"ref": 1}, "c1")]}, {"content": "ok"}]
        await self.rt.submit(self.program, "go")
        await self.status_is("waiting_approval")
        await self.rt.set_control(self.program, "user")
        row = self.db.one("SELECT id FROM approvals WHERE status='pending'")
        await self.rt.resolve_approval(row["id"], "approve")
        await self.settle()
        self.assertEqual(self.ctx.programd.calls, [])
        self.assertTrue(self.hist()[2]["content"].startswith("A human has control"))


class PauseKillTests(Base):
    async def test_paused_program_starts_nothing_until_resumed(self):
        await self.rt.set_paused(self.program, True)
        self.assertEqual(self.db.one("SELECT paused FROM programs WHERE id=?", (self.program,))["paused"], 1)
        await self.rt.submit(self.program, "go")
        await asyncio.sleep(0.05)
        self.assertEqual(self.stub.requests, [])
        self.assertEqual(self.rt.status(self.program)["status"], "paused")
        await self.rt.set_paused(self.program, False)
        await self.settle()
        self.assertEqual(len(self.stub.requests), 1)
        self.assertEqual(self.rt.status(self.program)["status"], "idle")
        self.assertEqual(self.db.one("SELECT paused FROM programs WHERE id=?", (self.program,))["paused"], 0)

    async def test_pause_mid_run_holds_before_the_next_step(self):
        hold = asyncio.Event()
        self.stub.script += [{"tool_calls": [S.tool_call("shell_exec", {"command": "x"})], "hold": hold},
                             {"content": "done"}]
        await self.rt.submit(self.program, "go")
        await S.wait_until(lambda: self.stub.requests)
        await self.rt.set_paused(self.program, True)
        self.assertEqual(self.rt.status(self.program)["status"], "working")      # finishing the current step
        hold.set()
        await self.status_is("paused")
        await asyncio.sleep(0.05)
        self.assertEqual(self.ctx.programd.calls, [])
        await self.rt.set_paused(self.program, False)
        await self.settle()
        self.assertEqual(self.ctx.programd.names(), ["shell_exec"])
        self.assertEqual(self.run_rows()[0]["status"], "done")

    async def test_paused_state_is_loaded_from_db_and_stop_while_paused(self):
        self.db.x("UPDATE programs SET paused=1 WHERE id=?", (self.program,))
        self.assertEqual(self.rt.status(self.program)["status"], "paused")
        await self.rt.submit(self.program, "queued")
        await self.rt.stop(self.program)
        await self.rt.set_paused(self.program, False)
        await asyncio.sleep(0.05)
        self.assertEqual(self.stub.requests, [])
        self.assertEqual(self.hist(), [{"role": "user", "content": "queued"}])

    async def test_kill_switch(self):
        hold = asyncio.Event()
        self.stub.script.append({"content": "x", "hold": hold})
        await self.rt.submit(self.program, "go")
        await S.wait_until(lambda: self.stub.requests)
        await self.rt.set_kill(True)
        hold.set()
        self.assertTrue(self.rt.kill)
        self.assertEqual(self.run_rows()[0]["status"], "stopped")
        self.assertEqual(self.rt.status(self.program)["status"], "idle")
        self.assertEqual(self.ctx.events.of("grid.updated"), [{"kill": True}])
        self.assertEqual(self.db.one("SELECT value FROM settings WHERE key='kill'")["value"], "1")
        with self.assertRaises(KillSwitchError):
            await self.rt.submit(self.program, "more")
        self.assertTrue(issubclass(KillSwitchError, RuntimeError))
        self.assertEqual(self.rt.routine_blocked(self.program), "kill switch is on")

        # Persisted across a restart.
        await self.rt.close()
        await self.boot()
        self.assertTrue(self.rt.kill)
        await self.rt.set_kill(False)
        self.assertEqual(self.ctx.events.of("grid.updated")[-1], {"kill": False})
        await self.run_to_end("back")
        self.assertEqual(self.run_rows()[-1]["status"], "done")


class ReasoningTests(Base):
    async def test_reasoning_content_round_trip(self):
        self.stub.script += [
            {"reasoning": "I should list files first.", "tool_calls": [S.tool_call("file_list", {}, "c1")]},
            {"reasoning": "Now I can answer.", "content": "Two files."},
        ]
        await self.run_to_end("how many files?")
        second = self.stub.requests[1]["messages"]
        self.assertEqual(second[2]["role"], "assistant")
        self.assertEqual(second[2]["reasoning_content"], "I should list files first.")
        self.assertEqual(second[2]["tool_calls"][0]["id"], "c1")
        tl = S.timeline(self.db, self.program)
        self.assertEqual((tl[1]["reasoning"], tl[1]["content"]), ("I should list files first.", ""))
        self.assertEqual((tl[-1]["reasoning"], tl[-1]["content"]), ("Now I can answer.", "Two files."))
        fields = [e["field"] for e in self.ctx.events.of("message.delta") if e["message_id"] == tl[-1]["id"]]
        self.assertEqual(sorted(set(fields)), ["content", "reasoning"])

        # Current DeepSeek rule: with tools in play, earlier reasoning is passed back on later turns too.
        await self.run_to_end("thanks")
        third = self.stub.requests[2]["messages"]
        self.assertEqual([m.get("reasoning_content") for m in third if m["role"] == "assistant"],
                         ["I should list files first.", "Now I can answer."])

    async def test_provider_that_rejects_reasoning_gets_spec_behaviour(self):
        self.stub.script += [
            {"reasoning": "old thoughts", "tool_calls": [S.tool_call("file_list", {}, "c1")]},
            {"reasoning": "old conclusion", "content": "First answer."},
        ]
        await self.run_to_end("one")
        self.stub.script += [
            {"status": 400, "error": "messages with role 'assistant' must not include reasoning_content"},
            {"reasoning": "new thoughts", "tool_calls": [S.tool_call("file_list", {}, "c2")]},
            {"reasoning": "new conclusion", "content": "Second answer."},
        ]
        await self.run_to_end("two")
        self.assertEqual(self.run_rows()[-1]["status"], "done")
        rejected, retried, last = self.stub.requests[2], self.stub.requests[3], self.stub.requests[4]
        self.assertTrue(any("reasoning_content" in m for m in rejected["messages"]))
        # Earlier runs: stripped.
        self.assertFalse(any("reasoning_content" in m for m in retried["messages"]))
        # Within the run: sent back on the assistant message that carries tool_calls, and only there.
        carrying = [m for m in last["messages"] if "reasoning_content" in m]
        self.assertEqual([(m["reasoning_content"], m["tool_calls"][0]["id"]) for m in carrying], [("new thoughts", "c2")])
        # The choice sticks for the provider.
        await self.run_to_end("three")
        self.assertFalse(any("reasoning_content" in m for m in self.stub.requests[-1]["messages"]))
        self.assertEqual(len(self.stub.requests), 6)

    async def test_inline_think_goes_to_reasoning_but_is_never_echoed(self):
        self.stub.script += [
            {"content": "<think>secret plan</think>\n\nChecking.", "tool_calls": [S.tool_call("file_list", {}, "c1")]},
            {"content": "Done."},
        ]
        await self.run_to_end()
        tl = S.timeline(self.db, self.program)
        self.assertEqual((tl[1]["reasoning"], tl[1]["content"]), ("secret plan", "Checking."))
        assistant = self.stub.requests[1]["messages"][2]
        self.assertEqual(assistant["content"], "Checking.")
        self.assertNotIn("reasoning_content", assistant)


class VisionTests(Base):
    provider_over = {"vision": 1}

    def setUp(self):
        self.shots = 0

        def shot(slug, call_id, args):
            self.shots += 1
            return {"ok": True, "text": "windows: terminal #%d" % self.shots,
                    "images": [{"mime": "image/png", "b64": PNG}], "meta": {}}
        self._shot = shot

    async def test_images_follow_tool_results_and_only_three_are_kept(self):
        self.ctx.programd.handlers["desktop_screenshot"] = self._shot
        self.stub.script += [
            {"tool_calls": [S.tool_call("desktop_screenshot", {}, "s1"), S.tool_call("file_list", {}, "f1")]},
            {"tool_calls": [S.tool_call("desktop_screenshot", {}, "s2")]},
            {"tool_calls": [S.tool_call("desktop_screenshot", {}, "s3")]},
            {"tool_calls": [S.tool_call("desktop_screenshot", {}, "s4")]},
            {"content": "seen it"},
        ]
        await self.run_to_end("look")
        second = self.stub.requests[1]["messages"]
        # user image message comes after the whole tool group, never between results.
        self.assertEqual([m["role"] for m in second], ["system", "user", "assistant", "tool", "tool", "user"])
        parts = second[-1]["content"]
        self.assertEqual([p["type"] for p in parts], ["text", "image_url"])
        self.assertEqual(parts[1]["image_url"]["url"], "data:image/png;base64," + PNG)
        S.assert_valid_transcript([m for m in second[1:] if not isinstance(m["content"], list)])

        last = self.stub.requests[-1]["messages"]
        images = [p for m in last if isinstance(m["content"], list) for p in m["content"] if p["type"] == "image_url"]
        self.assertEqual(len(images), 3)
        first_shot = next(m for m in last if m["role"] == "tool" and m["tool_call_id"] == "s1")
        self.assertIn("no longer attached", first_shot["content"])
        self.assertNotIn("no longer attached", next(m for m in last if m.get("tool_call_id") == "s4")["content"])

        # Stored for the UI.
        card_rows = [m for m in S.timeline(self.db, self.program) if m["kind"] == "tool_call" and m["tool"]["name"] == "desktop_screenshot"]
        self.assertEqual(len(card_rows), 4)
        self.assertTrue(all(m["tool"]["has_image"] and bytes(m["image"]) == base64.b64decode(PNG) for m in card_rows))
        updated = [e["message"] for e in self.ctx.events.of("message.updated") if e["message"]["id"] == card_rows[0]["id"]]
        self.assertTrue(updated[-1]["tool"]["has_image"])
        # History itself never contains image data.
        self.assertNotIn(PNG[:40], json.dumps(self.hist()))


class NoVisionTests(Base):
    async def test_images_are_dropped_from_request_but_stored(self):
        self.ctx.programd.handlers["desktop_screenshot"] = {"ok": True, "text": "windows: none",
                                                        "images": [{"mime": "image/png", "b64": PNG}]}
        self.stub.script += [{"tool_calls": [S.tool_call("desktop_screenshot", {}, "s1")]}, {"content": "ok"}]
        await self.run_to_end()
        second = self.stub.requests[1]
        self.assertNotIn("image_url", json.dumps(second))
        self.assertIn("cannot see images", second["messages"][3]["content"])
        self.assertTrue(self.cards()[0]["has_image"])
        self.assertIsNotNone(S.timeline(self.db, self.program)[1]["image"])


class CompactionTests(Base):
    provider_over = {"context_tokens": 30000}

    async def test_long_run_is_compacted_and_stays_valid(self):
        self.ctx.programd.handlers["shell_exec"] = lambda slug, call_id, args: {
            "ok": True, "text": "output of %s\n" % args["command"] + "data " * 2400, "images": []}
        state = {"n": 0, "summaries": 0}

        def reply(body):
            if not body.get("tools"):                      # the summary request
                state["summaries"] += 1
                self.assertIn("<transcript>", body["messages"][1]["content"])
                return {"content": "SUMMARY: the user wants twelve commands run; several are done."}
            S.assert_valid_transcript(body["messages"][1:])
            state["n"] += 1
            if state["n"] <= 24:
                return {"content": "step %d" % state["n"],
                        "tool_calls": [S.tool_call("shell_exec", {"command": "cmd-%d" % state["n"]}, "c%d" % state["n"])]}
            return {"content": "all done"}

        self.stub.default = reply
        await self.run_to_end("run twelve commands")
        self.assertEqual(self.run_rows()[0]["status"], "done")
        self.assertEqual(len(self.ctx.programd.calls), 24)
        self.assertGreaterEqual(state["summaries"], 1)
        self.assertLess(state["summaries"], 6)              # not once per step

        hist = self.hist()
        S.assert_valid_transcript(hist)
        self.assertTrue(hist[0].get("_summary"))
        self.assertIn("SUMMARY: the user wants twelve commands", hist[0]["content"])
        self.assertEqual(sum(1 for m in hist if m.get("_summary")), 1)
        self.assertEqual(hist[-1]["content"], "all done")
        # The model kept getting requests within budget, with the summary in front.
        agent_requests = [r for r in self.stub.requests if r.get("tools")]
        for request in agent_requests:
            self.assertLess(compact.estimate_tokens(request["messages"]) + self.rt._tools_tokens, 30000)
        self.assertIn("[Summary of the earlier conversation", agent_requests[-1]["messages"][1]["content"])
        self.assertFalse(any("_summary" in m for m in agent_requests[-1]["messages"]))
        notices = [m["content"] for m in S.timeline(self.db, self.program) if m["kind"] == "notice"]
        self.assertTrue(any("condensed" in n for n in notices))
        # The UI timeline is untouched by compaction.
        self.assertEqual(len(self.cards()), 24)

    async def test_summary_failure_does_not_stop_the_run(self):
        self.ctx.programd.handlers["shell_exec"] = {"ok": True, "text": "z" * 30000, "images": []}
        state = {"n": 0}

        def reply(body):
            if not body.get("tools"):
                return {"status": 400, "error": "summary refused"}
            S.assert_valid_transcript(body["messages"][1:])
            state["n"] += 1
            if state["n"] <= 6:
                return {"tool_calls": [S.tool_call("shell_exec", {"command": "c"}, "c%d" % state["n"])]}
            return {"content": "finished"}

        self.stub.default = reply
        await self.run_to_end("go")
        self.assertEqual(self.run_rows()[0]["status"], "done")
        hist = self.hist()
        S.assert_valid_transcript(hist)
        self.assertTrue(hist[0].get("_summary"))
        self.assertIn("The user said: go", hist[0]["content"])


class CrashRecoveryTests(Base):
    async def boot(self):
        # Simulate a server that died mid-run: a running run, a half-answered tool group, an open
        # tool card, a card awaiting approval and its pending approval.
        db = self.db
        run = db.x("INSERT INTO runs(program_id, source, status, steps, started_at) VALUES(?, 'user', 'running', 1, 'x')", (self.program,))
        done = db.x("INSERT INTO runs(program_id, source, status, steps, started_at) VALUES(?, 'user', 'done', 1, 'x')", (self.program,))
        calls = [{"id": cid, "type": "function", "function": {"name": "shell_exec", "arguments": "{}"}} for cid in ("a", "b", "c")]
        for msg in ({"role": "user", "content": "do three things"},
                    {"role": "assistant", "content": "", "tool_calls": calls, "reasoning_content": "hmm"},
                    {"role": "tool", "tool_call_id": "a", "content": "A done"}):
            db.x("INSERT INTO history(program_id, run_id, msg, created_at) VALUES(?,?,?,'x')", (self.program, run, json.dumps(msg)))

        def card(status, call_id, run_id=run):
            return db.x("INSERT INTO messages(program_id, run_id, role, kind, content, reasoning, tool, source, created_at) "
                        "VALUES(?,?,'tool','tool_call','','',?,'user','x')",
                        (self.program, run_id, json.dumps({"call_id": call_id, "name": "shell_exec", "args": {},
                                                       "status": status, "result": ""})))
        self.card_ok = card("ok", "a")
        self.card_running = card("running", "b")
        self.card_waiting = card("awaiting_approval", "c")
        self.approval = db.x("INSERT INTO approvals(program_id, message_id, tool, args, status, created_at) "
                             "VALUES(?,?,'shell_exec','{}','pending','x')", (self.program, self.card_waiting))
        self.crashed_run, self.done_run = run, done
        await super().boot()

    async def test_interrupted_run_is_closed_on_start(self):
        runs = {r["id"]: r for r in self.run_rows()}
        self.assertEqual(runs[self.crashed_run]["status"], "interrupted")
        self.assertIsNotNone(runs[self.crashed_run]["ended_at"])
        self.assertEqual(runs[self.done_run]["status"], "done")

        hist = self.hist()
        S.assert_valid_transcript(hist)
        self.assertEqual([m.get("tool_call_id") for m in hist[2:]], ["a", "b", "c"])
        self.assertEqual(hist[2]["content"], "A done")
        self.assertIn("server restarted", hist[3]["content"])

        tools = {m["id"]: m["tool"]["status"] for m in S.timeline(self.db, self.program) if m["kind"] == "tool_call"}
        self.assertEqual(tools, {self.card_ok: "ok", self.card_running: "cancelled", self.card_waiting: "cancelled"})
        self.assertEqual(self.db.one("SELECT status FROM approvals WHERE id=?", (self.approval,))["status"], "expired")
        self.assertEqual(self.ctx.events.of("approval.resolved")[0]["approval"]["status"], "expired")
        notice = S.timeline(self.db, self.program)[-1]
        self.assertEqual(notice["kind"], "notice")
        self.assertIn("restarted", notice["content"])
        self.assertEqual(self.rt.status(self.program), {"status": "idle", "status_detail": "", "control": "program"})
        with self.assertRaises(RuntimeError):
            await self.rt.resolve_approval(self.approval, "approve")

        # And the program works again, sending a transcript the provider accepts.
        await self.run_to_end("continue please")
        request = self.stub.requests[-1]["messages"]
        S.assert_valid_transcript(request[1:])
        self.assertEqual(request[-1], {"role": "user", "content": "continue please"})
        self.assertEqual(self.run_rows()[-1]["status"], "done")

    async def test_graceful_close_marks_run_interrupted(self):
        hold = asyncio.Event()
        self.stub.script.append({"tool_calls": [S.tool_call("shell_exec", {"command": "x"}, "z1")]})
        never = asyncio.Event()

        async def hang(slug, call_id, args):
            await never.wait()

        self.ctx.programd.handlers["shell_exec"] = hang
        await self.rt.submit(self.program, "go")
        await S.wait_until(lambda: self.ctx.programd.calls)
        await self.rt.close()
        hold.set()
        self.assertEqual(self.run_rows()[-1]["status"], "interrupted")
        S.assert_valid_transcript(self.hist())
        self.assertNotIn("running", [c["status"] for c in self.cards()])


class RoutineTests(Base):
    def add_routine(self, **over):
        row = {"program_id": self.program, "name": "Morning scan", "schedule": "every 1d", "prompt": "Scan the news.", "enabled": 1}
        row.update(over)
        return self.db.x("INSERT INTO routines(%s) VALUES(%s)" % (", ".join(row), ", ".join("?" for _ in row)),
                         tuple(row.values()))

    async def test_run_routine_now(self):
        rid = self.add_routine()
        self.stub.script.append({"content": "Scanned."})
        message = await self.rt.run_routine(rid)
        self.assertEqual((message["source"], message["content"], message["role"]), ("routine", "Scan the news.", "user"))
        await self.settle()
        sent = self.stub.requests[0]["messages"][1]["content"]
        self.assertIn('[Scheduled routine "Morning scan"', sent)
        self.assertIn("Scan the news.", sent)
        row = self.db.one("SELECT * FROM routines WHERE id=?", (rid,))
        self.assertEqual(row["last_status"], "ok")
        self.assertIsNotNone(row["last_run_at"])
        self.assertEqual(self.run_rows()[0]["source"], "routine")

    async def test_routine_error_status_and_blocking(self):
        rid = self.add_routine()
        self.stub.script.append({"status": 400, "error": "bad request"})
        await self.rt.run_routine(rid)
        await self.settle()
        self.assertEqual(self.db.one("SELECT last_status FROM routines WHERE id=?", (rid,))["last_status"], "error")
        with self.assertRaises(LookupError):
            await self.rt.run_routine(4242)
        await self.rt.set_paused(self.program, True)
        self.assertEqual(self.rt.routine_blocked(self.program), "program is paused")
        with self.assertRaises(RuntimeError):
            await self.rt.run_routine(rid)
        await self.rt.set_paused(self.program, False)
        self.assertIsNone(self.rt.routine_blocked(self.program))
        self.assertEqual(self.rt.routine_blocked(777), "program no longer exists")

    async def test_scheduler_fires_due_routine_through_runtime(self):
        from cybertron.scheduler import to_iso, utc_now
        from datetime import timedelta
        rid = self.add_routine(next_run_at=to_iso(utc_now() - timedelta(minutes=1)))
        self.stub.script.append({"content": "Scanned."})
        self.assertEqual(await self.rt.scheduler.tick(), [rid])
        await self.settle()
        self.assertIn(("system", "routine.run"), [(a, b) for a, b, _ in self.ctx.audit.entries])
        self.assertEqual(self.db.one("SELECT last_status FROM routines WHERE id=?", (rid,))["last_status"], "ok")


class ProviderApiTests(Base):
    async def test_test_provider_and_list_models(self):
        self.stub.script += [{"content": "pong"}, {"tool_calls": [S.tool_call("ping", {"value": "ok"})]}]
        row = self.db.one("SELECT * FROM providers WHERE id=?", (self.pid,))
        out = await self.rt.test_provider(row)
        self.assertEqual((out["ok"], out["tools_ok"], out["detail"]), (True, True, "pong"))
        self.assertEqual(await self.rt.list_models(row), ["alpha", "stub-model"])


if __name__ == "__main__":
    unittest.main()
