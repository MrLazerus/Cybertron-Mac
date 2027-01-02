"""server/cybertron/secret_guard.py and where it is used: no value of a secret in what is stored, shown, sent to the
model or logged. In the real server with the real runtime."""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import secrets
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_mcp_runtime as real  # noqa: E402 - the real runtime in the real app
import test_programd_tools as tools  # noqa: E402
import test_runtime_support as S  # noqa: E402

from cybertron import runtime, secret_guard  # noqa: E402
from cybertron_common.redact import Redactor  # noqa: E402

GONE = "[secret SHOP_KEY hidden]"


def fake_key(size: int = 24) -> str:
    """Looks like no provider's key, and is another one in each run."""
    return "zz" + secrets.token_urlsafe(size)


def env(name, value):
    return {"name": name, "kind": "note", "env": {name: value}}


class Case(real.Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.key = fake_key()
        await self.put(env("SHOP_KEY", self.key))
        self.events = []
        publish = self.ctx.events.publish
        self.ctx.events.publish = lambda kind, data=None: (self.events.append((kind, json.loads(json.dumps(data, default=str)))), publish(kind, data))[1]

    def stored(self, *tables):
        return "\n".join(json.dumps({k: v for k, v in row.items() if not isinstance(v, bytes)}, default=str)
                         for table in tables or ("messages", "history", "runs", "approvals", "audit", "pending_inputs")
                         for row in self.ctx.db.q("SELECT * FROM " + table))

    def nowhere(self, value=None):
        for where in (self.stored(), json.dumps(self.stub.requests), json.dumps(self.events)):
            self.assertNotIn(value or self.key, where)

    async def shell(self, command, program=None, **reply):
        self.stub.script += [{"tool_calls": [S.tool_call("shell_exec", {"command": command}, "c" + secrets.token_hex(4))]},
                             {"content": "done", **reply}]
        await self.say(program=program)
        return (await self.tools(program))[-1]


class TextTests(Case):
    async def test_the_output_of_a_tool(self):
        self.assertEqual((await self.shell("echo " + self.key))["result"].strip().splitlines()[-1], GONE)
        self.assertIn(GONE, json.dumps(self.stub.requests[-1]))
        self.nowhere()

    async def test_encoded(self):
        blob = base64.b64encode(("user:" + self.key).encode()).decode()
        self.assertNotIn(blob, (await self.shell("echo " + blob))["result"])
        self.assertNotIn(blob, self.stored())

    async def test_what_the_model_says_piece_by_piece(self):
        self.stub.script.append({"content": "Your key is %s. Bye." % self.key, "reasoning": "hm %s hm" % self.key, "piece": 3})
        await self.say()
        last = (await self.messages())[-1]
        self.assertEqual(last["content"], "Your key is %s. Bye." % GONE)
        self.nowhere()
        for size in (5, 9):                                     # nor put together from the pieces that were sent
            shown = "".join(str(data.get("delta") or data.get("text") or "") for kind, data in self.events
                            if isinstance(data, dict) and "delta" in kind)
            self.assertIn("Your key is", shown)
            self.assertNotIn(self.key[:size + 3], shown)

    async def test_what_the_user_writes(self):
        self.stub.script.append({"content": "ok"})
        await self.say("use " + self.key)
        self.assertIn("use " + GONE, (await self.messages())[0]["content"])
        self.nowhere()

    async def test_an_approval(self):
        await self.call("PUT", self.url, {"approval_mode": "ask"})
        self.stub.script += [{"tool_calls": [S.tool_call("shell_exec", {"command": "curl -H 'X: %s' x" % self.key}, "c1")]}, {"content": "ok"}]
        await self.say(wait=False)
        await S.wait_until(lambda: self.ctx.db.q("SELECT id FROM approvals WHERE status='pending'"), 10)
        self.assertIn(GONE, self.ctx.db.one("SELECT args FROM approvals")["args"])
        await self.call("POST", "/api/approvals/%d" % self.ctx.db.one("SELECT id FROM approvals")["id"], {"decision": "deny"})
        await self.quiet()
        self.nowhere()

    async def test_the_audit_log_and_answers_with_errors(self):
        self.ctx.audit.log("system", "test", {"error": "bad " + self.key})
        self.assertIn("bad [secret hidden]", self.stored("audit"))
        answer = await self.call("PUT", self.url + "/resources", {"resources": [{"name": "x", "kind": self.key}]}, expect=400)
        self.assertNotIn(self.key, json.dumps(answer))

    async def test_logs_with_a_traceback(self):
        out = io.StringIO()
        handler = logging.StreamHandler(out)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logging.getLogger().addHandler(handler)
        self.addCleanup(logging.getLogger().removeHandler, handler)
        undo = secret_guard.guard_logs(self.ctx.guard)
        self.addCleanup(undo)
        self.ctx.guard.of(None)
        try:
            raise ValueError("no " + self.key)
        except ValueError:
            logging.getLogger("cybertron.test").exception("failed for %s", self.key)
        self.assertNotIn(self.key, out.getvalue())
        self.assertIn("failed for [secret hidden]", out.getvalue())
        self.assertIn("Traceback", out.getvalue())
        undo()
        self.assertNotIsInstance(handler.formatter, secret_guard.LogFormatter)

    async def test_short_values_are_left_alone(self):
        await self.put(env("PIN", "1234567"))
        self.assertIn("1234567", (await self.shell("echo 1234567"))["result"])


class DetailTests(Case):
    async def test_arguments_stay_json(self):
        """With a new line before it, the rest of the secret is completed by what JSON writes for that."""
        value = "n" + self.key
        red = Redactor({value: "K"})
        call = {"id": "c", "type": "function", "function": {"name": "file_write", "arguments": json.dumps({"content": "a\n" + self.key, "b": value})}}
        msg = secret_guard.clean_message({"role": "assistant", "tool_calls": [call]}, red)
        text = msg["tool_calls"][0]["function"]["arguments"]
        self.assertIsInstance(json.loads(text), dict)
        self.assertNotIn(value, text)

    async def test_the_line_about_what_it_does_is_cleaned_before_it_is_cut(self):
        await self.shell("echo %s %s" % ("x" * 70, self.key))
        self.assertIn("working", json.dumps(self.events))
        self.nowhere(self.key[:8])

    async def test_offsets_of_the_pieces_fit_the_text_that_is_stored(self):
        self.stub.script.append({"content": "Your key is %s. And then some more text." % self.key, "piece": 4})
        await self.say()
        text, joined = (await self.messages())[-1]["content"], ""
        for data in [data for kind, data in self.events if kind == "message.delta" and data["field"] == "content"]:
            self.assertEqual(data["offset"], len(joined))
            joined += data["text"]
        self.assertTrue(joined)
        self.assertTrue(text.startswith(joined))

    async def test_a_save_that_changes_no_secret_starts_nothing_again(self):
        scrubber = secret_guard.Scrubber(self.ctx.db, self.ctx.guard)
        await scrubber.run(lambda: False)
        await self.put({**env("SHOP_KEY", ""), "notes": "new"})
        self.assertEqual(self.ctx.db.one("SELECT notes FROM resources")["notes"], "new")
        self.assertTrue(scrubber.done())
        await self.put({**env("SHOP_KEY", self.key), "notes": "newer"})     # typed again, but the same
        self.assertTrue(scrubber.done())

    async def test_the_test_of_a_model(self):
        async def answer(program_id):
            return {"ok": False, "detail": "bad key " + self.key}
        self.ctx.runtime.test_program_model = answer
        reply = await self.call("POST", self.url + "/model-test", {})
        self.assertEqual(reply["detail"], "bad key " + GONE)


class WhoseTests(Case):
    async def test_secrets_of_others(self):
        other = await self.make_program("Other")
        short = "k9" + secrets.token_hex(4)                     # 10 characters
        await self.put(env("SHOP_KEY", self.key), env("SHORT_KEY", short))
        result = (await self.shell("echo %s %s" % (self.key, short), other))["result"]
        self.assertIn("[secret hidden]", result)
        self.assertNotIn("SHOP_KEY", result)                    # says nothing about what the other one has
        self.assertIn(short, result)                            # or a program could find it out by trying
        mine = (await self.shell("echo %s %s" % (self.key, short)))["result"]
        self.assertIn(GONE, mine)
        self.assertIn("[secret SHORT_KEY hidden]", mine)

    async def test_guessing_a_short_secret_that_is_kept_from_the_program(self):
        short = "k9" + secrets.token_hex(4)
        kept = {"kind": "api", "location": "https://shop.example", "delivery": "server"}
        await self.put({"name": "A", "env": {"SHORT_KEY": short}, **kept}, {"name": "B", "env": {"SHOP_KEY": self.key}, **kept})
        result = (await self.shell("echo %s %s" % (short, self.key)))["result"]
        self.assertIn(short, result)
        self.assertIn(GONE, result)
        self.assertNotIn(short, self.ctx.guard.text("x " + short))              # the log is not for programs

    async def test_the_keys_of_providers(self):
        key = fake_key()
        await self.call("POST", "/api/providers", {"name": "P2", "base_url": self.stub.base_url, "model": "m", "api_key": key}, expect=201)
        tool = await self.shell("echo " + key)
        self.assertIn("belongs to Cybertron itself", tool["result"])        # a fixed rule of the admin features: it does not even run
        self.assertIn("[secret hidden]", tool["args"]["command"])
        self.assertEqual(self.ctx.guard.text("it is " + key, self.ctx.db.one("SELECT id FROM programs")["id"]), "it is [secret hidden]")       # where it turns up by itself
        self.nowhere(key)

    async def test_a_changed_secret_counts_at_once(self):
        new = fake_key()
        await self.put(env("SHOP_KEY", new))
        self.assertIn(GONE, (await self.shell("echo " + new))["result"])


class FillInTests(Case):
    async def use(self, name, **args):
        self.stub.script += [{"tool_calls": [S.tool_call(name, args, "c" + secrets.token_hex(4))]}, {"content": "done"}]
        await self.say()
        return (await self.tools())[-1]

    async def test_a_file_that_is_read_and_written_back_keeps_the_value(self):
        tool = await self.use("file_write", path="app.ini", content="key = %s\n" % GONE)
        self.assertEqual(tool["status"], "ok", tool)
        self.assertEqual(self.ctx.programd.backend.calls[-1][2]["content"], "key = %s\n" % self.key)
        self.assertIn(GONE, tool["args"]["content"])
        self.nowhere()
        tool = await self.use("file_read", path="app.ini")
        self.assertIn("key = " + GONE, tool["result"])

    TOOLS = (("file_write", {"path": "a"}, "content"), ("file_edit", {"path": "a", "old_string": "x"}, "new_string"),
             ("file_edit", {"path": "a", "new_string": "x"}, "old_string"), ("browser_type", {"ref": 1}, "text"), ("desktop_type", {}, "text"))

    async def refused(self, text):
        before = len(self.ctx.programd.backend.calls)
        for name, args, field in self.TOOLS:
            with self.subTest(name + " " + field):
                tool = await self.use(name, **args, **{field: "one\n%s\ntwo" % text})
                self.assertEqual((tool["status"], tool["result"]), ("error", runtime.EDIT_THE_REST))
        self.assertEqual(len(self.ctx.programd.backend.calls), before)

    async def written(self, text, value):
        for name, args, field in self.TOOLS:
            with self.subTest(name + " " + field):
                tool = await self.use(name, **args, **{field: "a %s b" % text})
                self.assertEqual(self.ctx.programd.backend.calls[-1][2][field], "a %s b" % value)
                self.assertIn(text, tool["args"][field])
        self.nowhere(value)

    async def test_only_what_the_program_has(self):
        await self.refused("[secret OTHER hidden]")
        await self.put({"name": "S", "kind": "api", "location": "https://shop.example", "delivery": "server", "env": {"SHOP_KEY": self.key}})
        await self.refused(GONE)

    async def test_what_was_encoded_and_what_has_no_name(self):
        for text in ("[secret SHOP_KEY hidden, encoded]", "[secret hidden]", GONE + " [secret hidden]"):
            await self.refused(text)
        blob = base64.b64encode(("user:" + self.key).encode()).decode()
        shown = self.ctx.guard.text("auth = " + blob, self.program["id"])       # as a file with it is shown
        self.assertIn("encoded", shown)
        await self.refused(shown)

    async def test_a_part_comes_back_and_only_the_right_one(self):
        password, token = fake_key(), fake_key()
        url = "https://me:%s@shop.example/v1?api_key=%s" % (password, token)
        await self.put(env("FEED_URL", url))
        line = "FEED_URL=%s # and %s\n" % (url, token)
        shown = self.ctx.guard.text(line, self.program["id"])
        self.assertEqual(shown, "FEED_URL=https://me:[secret FEED_URL_password hidden]@shop.example/v1?api_key=[secret FEED_URL_parameter_api_key hidden]"
                                " # and [secret FEED_URL_parameter_api_key hidden]\n")
        await self.use("file_write", path=".env", content=shown)
        self.assertEqual(self.ctx.programd.backend.calls[-1][2]["content"], line)
        await self.written("[secret FEED_URL_password hidden]", password)
        await self.written("[secret FEED_URL_parameter_api_key hidden]", token)
        await self.refused("[secret FEED_URL_user hidden]")
        await self.put(env("FEED_URL", url.replace("me:%s@" % password, "")))       # changed since the text was shown
        await self.refused("[secret FEED_URL_password hidden]")
        await self.written("[secret FEED_URL_parameter_api_key hidden]", token)

    async def test_tools_that_would_pass_it_on(self):
        before = len(self.ctx.programd.backend.calls)
        for name, args in (("browser_eval", {"expression": "x.value = '[secret hidden]'"}), ("browser_eval", {"expression": GONE})):
            tool = await self.use(name, **args)
            self.assertEqual((tool["status"], tool["result"]), ("error", runtime.LEAVE_IT_OUT))
        self.assertEqual(len(self.ctx.programd.backend.calls), before)
        state = self.ctx.runtime._states[self.program["id"]]
        for name in ("mcp__files__write_file", "secret_http_request"):
            for text in (GONE, "[secret hidden]", "[secret SHOP_KEY hidden, encoded]"):
                self.assertEqual(self.ctx.runtime._refused_here(state, name, {"a": {"body": ["x " + text]}}), runtime.LEAVE_IT_OUT)
            self.assertEqual(self.ctx.runtime._refused_here(state, name, {"a": "a secret, hidden"}), "")

    async def test_a_name_that_stands_for_two_values(self):
        other = fake_key()
        await self.put({**env("SHOP_KEY", self.key), "name": "A"}, {**env("SHOP_KEY", other), "name": "B"})
        await self.refused(GONE)
        await self.put({**env("SHOP_KEY", self.key), "name": "A"}, {**env("SHOP_KEY", self.key), "name": "B"})
        await self.written(GONE, self.key)

    async def test_the_user_is_not_asked_about_what_is_refused(self):
        await self.call("PUT", self.url, {"approval_mode": "ask"})
        await self.refused("[secret hidden]")
        self.assertEqual(self.ctx.db.q("SELECT id FROM approvals"), [])

    async def test_a_secret_that_goes_while_the_user_is_asked(self):
        await self.call("PUT", self.url, {"approval_mode": "ask"})
        before = len(self.ctx.programd.backend.calls)
        self.stub.script += [{"tool_calls": [S.tool_call("file_write", {"path": "a", "content": GONE}, "c1")]}, {"content": "ok"}]
        await self.say(wait=False)
        await S.wait_until(lambda: self.ctx.db.q("SELECT id FROM approvals WHERE status='pending'"), 10)
        await self.put()
        await self.call("POST", "/api/approvals/%d" % self.ctx.db.one("SELECT id FROM approvals")["id"], {"decision": "approve"})
        await self.quiet()
        tool = (await self.tools())[-1]
        self.assertEqual((tool["status"], tool["result"]), ("error", runtime.EDIT_THE_REST))
        self.assertEqual(len(self.ctx.programd.backend.calls), before)

    async def test_a_command_with_it_is_refused(self):
        before = len(self.ctx.programd.backend.calls)
        tool = await self.shell("curl -H 'X: %s' https://shop.example" % GONE)
        self.assertEqual((tool["status"], tool["result"]), ("error", runtime.USE_THE_NAME))
        self.assertEqual(len(self.ctx.programd.backend.calls), before)


class ScrubTests(Case):
    def old(self, value, n=1):
        """What an older version has stored."""
        pid, db = self.program["id"], self.ctx.db
        with db.tx():
            for _ in range(n):
                db.x("INSERT INTO messages(program_id, role, kind, content, reasoning, tool, created_at) VALUES(?,?,?,?,?,?,?)",
                     (pid, "assistant", "text", "a " + value, "b " + value, json.dumps({"result": value}), "2026-01-01T00:00:00Z"))
                db.x("INSERT INTO history(program_id, msg) VALUES(?,?)", (pid, json.dumps({"role": "assistant", "content": "h " + value, "tool_calls": [
                    {"id": "c", "type": "function", "function": {"name": "shell_exec", "arguments": json.dumps({"command": value})}}]})))
                db.x("INSERT INTO audit(at, actor, action, detail) VALUES(?,?,?,?)", ("2026-01-01T00:00:00Z", "x", "y", json.dumps({"args": value})))

    async def test_everything_that_was_stored(self):
        self.old(self.key, 3)
        scrubber = secret_guard.Scrubber(self.ctx.db, self.ctx.guard)
        self.ctx.db.set_setting(secret_guard.SCRUBBED, "{}")
        self.assertTrue(await scrubber.run(lambda: False))
        self.assertTrue(scrubber.done())
        self.assertNotIn(self.key, self.stored())
        self.assertIn("h " + GONE, self.stored("history"))
        for row in self.ctx.db.q("SELECT msg FROM history"):
            self.assertEqual(json.loads(json.loads(row["msg"])["tool_calls"][0]["function"]["arguments"]), {"command": GONE})

    async def test_it_goes_on_where_it_was(self):
        await self.ctx.secrets.close()                          # which does the same in the background
        self.old(self.key, secret_guard.SCRUB_ROWS + 5)
        scrubber = secret_guard.Scrubber(self.ctx.db, self.ctx.guard)
        self.ctx.db.set_setting(secret_guard.SCRUBBED, "{}")
        asked = []
        self.assertFalse(await scrubber.run(lambda: len(asked) >= 1 or asked.append(1)))
        at = json.loads(self.ctx.db.get_setting(secret_guard.SCRUBBED))
        self.assertEqual(at["table"], "messages")
        self.assertGreater(at["id"], 0)
        self.assertIn(self.key, self.stored("messages"))
        self.assertTrue(await secret_guard.Scrubber(self.ctx.db, self.ctx.guard).run(lambda: False))
        self.assertNotIn(self.key, self.stored())

    async def test_a_new_secret_starts_it_again(self):
        scrubber = secret_guard.Scrubber(self.ctx.db, self.ctx.guard)
        await scrubber.run(lambda: False)
        self.assertTrue(scrubber.done())
        value = fake_key()
        self.old(value)
        await self.put(env("SHOP_KEY", self.key), env("NEW_KEY", value))
        self.assertFalse(scrubber.done())
        await scrubber.run(lambda: False)
        self.assertNotIn(value, self.stored())

    async def test_a_secret_is_not_taken_out_of_where_it_is_kept(self):
        await secret_guard.Scrubber(self.ctx.db, self.ctx.guard).run(lambda: False)
        self.assertIn(self.key, self.ctx.db.one("SELECT env FROM resources")["env"])


class TerminalLogTests(tools.Base):
    async def test_the_log_on_the_screen_of_the_program(self):
        key = fake_key()
        (self.base / "program.env").write_text("SHOP_KEY=%s\n" % key, encoding="utf-8")
        result = await self.tool("shell_exec", command='echo "a $SHOP_KEY b"; echo ' + key)
        self.assertIn(key, result.text)                         # the program has it; the server takes it out of the answer
        text = (self.home / ".cybertron" / "terminal.log").read_text(encoding="utf-8")
        self.assertNotIn(key, text)
        self.assertIn("a %s b" % GONE, text)


if __name__ == "__main__":
    unittest.main()
