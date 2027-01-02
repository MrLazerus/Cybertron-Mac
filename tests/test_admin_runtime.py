"""The places where the runtime asks the admin features (SPEC section 13): real runs, from a message to the tool daemon."""

from __future__ import annotations

from admin_runtime_support import RuntimeCase, tool_call, wait_until

from cybertron.admin import prices


class HookTests(RuntimeCase):
    async def rule(self, text: str) -> None:
        await self.call("POST", "/api/admin/rules", {"text": text})

    async def test_a_blocked_command_never_reaches_the_program(self):
        await self.rule("never delete anything outside Projects")
        await self.say("clean up", {"tool_calls": [tool_call("shell_exec", {"command": "rm -rf ~/Documents"}, "c1")]}, {"content": "I could not."})
        await self.quiet()
        self.assertEqual(self.ran(), [])
        answer = next(m for m in self.stub.requests[-1]["messages"] if m["role"] == "tool")
        self.assertIn("never delete anything outside Projects", answer["content"])
        self.assertIn("Rules of the user", self.stub.requests[0]["messages"][0]["content"])
        run = await self.last_run()
        self.assertEqual([e["kind"] for e in run["events"]], ["run_started", "model_call", "rule", "tool", "model_call", "run_ended"])
        self.assertEqual(run["run"]["problems"], 2)
        self.assertEqual(self.ctx.db.q("SELECT * FROM approvals"), [])

    async def test_a_rule_asks_even_when_the_program_may_do_everything(self):
        await self.rule("ask me before running git push")
        await self.say("push", {"tool_calls": [tool_call("shell_exec", {"command": "git push"}, "c1")]}, {"content": "Done."})
        card = await self.pending()
        self.assertIn("git push", card["rule"]["text"])
        self.assertEqual(self.ran(), [])
        await self.call("POST", "/api/approvals/%d" % card["id"], {"decision": "approve", "always": True}, expect=403)
        await self.call("POST", "/api/approvals/%d" % card["id"], {"decision": "approve"})
        await self.quiet()
        self.assertEqual(self.ran(), ["shell_exec"])
        kinds = [(e["kind"], e["status"]) for e in (await self.last_run())["events"]]
        self.assertIn(("approval", "pending"), kinds)
        self.assertIn(("approval", "approved"), kinds)

    async def test_denied_is_not_done(self):
        await self.rule("ask me before running git push")
        await self.say("push", {"tool_calls": [tool_call("shell_exec", {"command": "git push"}, "c1")]}, {"content": "Fine."})
        card = await self.pending()
        await self.call("POST", "/api/approvals/%d" % card["id"], {"decision": "deny"})
        await self.quiet()
        self.assertEqual(self.ran(), [])

    async def test_a_rule_that_came_while_the_card_waited(self):
        await self.rule("ask me before running \"ls\"")
        await self.say("look", {"tool_calls": [tool_call("shell_exec", {"command": "ls"}, "c1")]}, {"content": "Fine."})
        card = await self.pending()
        await self.rule("never run \"ls\"")
        await self.call("POST", "/api/approvals/%d" % card["id"], {"decision": "approve"})
        await self.quiet()
        self.assertEqual(self.ran(), [])

    async def test_the_cost_rule_stops_a_run_for_a_question(self):
        prices.write(self.ctx.db, {"%d:stub-model" % self.provider["id"]: {"in": 0, "out": 10_000}})
        await self.rule("ask me before anything costs over $5")
        step = {"tool_calls": [tool_call("shell_exec", {"command": "ls"}, "c1")], "usage": {"prompt_tokens": 1, "completion_tokens": 600}}
        await self.say("work", step, {"content": "Done."})
        card = await self.pending()
        self.assertEqual(card["tool"], "model_call")
        self.assertEqual(len(self.stub.requests), 1)
        await self.call("POST", "/api/approvals/%d" % card["id"], {"decision": "approve"})
        await self.quiet()
        self.assertEqual(len(self.stub.requests), 2)
        self.assertEqual((await self.last_run())["run"]["outcome"], "done")

    async def test_no_to_the_cost_ends_the_run(self):
        await self.rule("ask me before anything costs over $5")
        await self.say("work")
        card = await self.pending()
        await self.call("POST", "/api/approvals/%d" % card["id"], {"decision": "deny"})
        await self.quiet()
        self.assertEqual(self.stub.requests, [])
        self.assertEqual((await self.last_run())["run"]["outcome"], "stopped")

    async def test_stop_while_a_rule_waits(self):
        await self.rule("ask me before running git push")
        await self.say("push", {"tool_calls": [tool_call("shell_exec", {"command": "git push"}, "c1")]})
        await self.pending()
        await self.call("POST", self.url + "/stop", {})
        await self.quiet()
        self.assertEqual(self.ran(), [])
        self.assertIn(("approval", "cancelled"), [(e["kind"], e["status"]) for e in (await self.last_run())["events"]])

    async def test_without_rules_nothing_changes(self):
        await self.say("hi", {"tool_calls": [tool_call("shell_exec", {"command": "rm -rf ~/Documents"}, "c1")]}, {"content": "Done."})
        await self.quiet()
        self.assertEqual(self.ran(), ["shell_exec"])
        self.assertNotIn("Rules of the user", self.stub.requests[0]["messages"][0]["content"])
        self.assertEqual(self.ctx.db.q("SELECT * FROM approvals"), [])

    async def test_a_broken_recorder_does_not_stop_a_program(self):
        self.admin.recorder.note = None
        await self.say("hi", {"content": "Hello."})
        await wait_until(lambda: self.ctx.db.one("SELECT 1 FROM runs WHERE status='done'"), 10)
