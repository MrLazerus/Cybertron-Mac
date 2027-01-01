"""POST /api/programs/{id}/model-test, and what the user reads when the endpoint does not have
the model or its host name does not resolve."""

from __future__ import annotations

import json
import os
import socket
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_foundation_support as F  # noqa: E402
import test_runtime_support as S  # noqa: E402
from test_runtime_loop import Base  # noqa: E402

from cybertron import llm  # noqa: E402
from cybertron.runtime import Runtime  # noqa: E402

LOCAL = "Local (Ollama on this Mac)"
GOOD = "qwen3.8:27b"
OVERRIDE_TEXT = ('This program\'s Model override is "test", but the provider "%s" has no such model. Clear Model '
                 "override in the program's settings to use the provider's model (%s)." % (LOCAL, GOOD))


def only_has(*models):
    """An endpoint that knows these models, and answers for others the way Ollama does."""
    def reply(body):
        if body["model"] not in models:
            return {"status": 404, "error": "model '%s' not found" % body["model"]}
        if body.get("tools") and "ping" in json.dumps(body["tools"]):
            return {"tool_calls": [S.tool_call("ping", {"value": "ok"})]}
        return {"content": "pong"}
    return reply


class DetectionTests(unittest.TestCase):
    def missing(self, status, payload, model="test"):
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        return llm.is_model_missing(status, llm.server_said(raw)[0], model)

    def test_known_wordings(self):
        def err(message, **more):
            return {"error": dict(more, message=message)}
        for status, payload, model in (
                (404, err("model 'test' not found", type="not_found_error"), "test"),
                (404, err('model "test" not found, try pulling it first'), "test"),
                (404, {"error": "model 'qwen3.8:27b' not found"}, "qwen3.8:27b"),
                (404, err("model test was not found"), "test"),
                (404, err("The model `org/Name-1.5` does not exist.", type="NotFoundError"), "org/Name-1.5"),
                (404, err("The model `x` does not exist or you do not have access to it."), "x"),
                (404, err("No access", code="model_not_found"), "x"),
                (400, err("Model Not Exist"), "x"),
                (400, err("Invalid model: x", type="invalid_model"), "x"),
                (400, err("Invalid model name passed in model=x. Call /v1/models"), "x"),
                (400, err("vendor/x is not a valid model ID"), "vendor/x"),
                (404, [err("models/test is not found for API version v1main, or is not supported for "
                           "generateContent.", status="NOT_FOUND")], "test"),
                (404, err("models/test is not found for API version v1main"), "models/test"),
                (404, err("Not found the model test or Permission denied"), "test"),
                (404, err("No endpoints found for vendor/x."), "vendor/x"),
                (400, err('Invalid model identifier "test"'), "test"),
                (404, {"type": "error", "error": {"type": "not_found_error", "message": "model: claude-x"}}, "claude-x")):
            self.assertTrue(self.missing(status, payload, model), payload)

    def test_other_errors_are_left_alone(self):
        for status, payload in (
                (404, "404 page not found"),
                (404, "<h1>The requested URL /v1/models/chat/completions was not found</h1>"),
                (404, {"detail": "Not Found"}),
                (404, {"error": "Cannot POST /model/test not found"}),
                (404, {"error": {"message": "model template not found"}}),
                (404, "/v1/models/test is not found"),
                (404, {"error": {"message": "models/other is not found for API version v1main"}}),
                (404, {"error": {"message": "Not found the model test-2 or Permission denied"}}),
                (404, {"error": {"message": "No endpoints found that support tool use."}}),
                (400, {"error": {"message": "model 'test' does not support tools"}}),
                (400, {"error": {"message": "This model's maximum context length is 4096 tokens"}}),
                (400, {"error": {"message": "bad"}, "input": "model 'test' not found"}),     # an echoed request
                (500, {"error": "model 'test' not found"}),
                (400, "")):
            self.assertFalse(self.missing(status, payload), payload)

    def test_explanations(self):
        exc = llm.LLMError("Model endpoint returned HTTP 404: " + "x" * 500, status=404)
        cfg = llm.ProviderConfig.from_row({"name": LOCAL, "model": GOOD})
        self.assertEqual(llm.explain_error(exc, cfg, "test"), str(exc))
        exc.model_missing = True
        text = llm.explain_error(exc, cfg, "test")
        self.assertTrue(text.startswith(OVERRIDE_TEXT), text)
        self.assertLess(len(text), len(OVERRIDE_TEXT) + 260)
        # Clearing an override that equals the provider's model would not help on its own.
        same = llm.explain_error(exc, cfg, GOOD + ":latest")
        self.assertIn("Settings > LLM Providers, and clear Model override", same)
        unset = llm.explain_error(exc, llm.ProviderConfig.from_row({"name": "X", "model": llm.MODEL_UNSET}), "test")
        self.assertIn("Choose one it offers in the program's settings.", unset)


class ModelTestTests(Base):
    provider_over = {"name": LOCAL, "model": GOOD}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.stub.default = only_has(GOOD)

    def override(self, name):
        self.db.x("UPDATE programs SET model=? WHERE id=?", (name, self.program))

    async def test_provider_model(self):
        out = await self.rt.test_program_model(self.program)
        self.assertGreaterEqual(out.pop("latency_ms"), 0)
        self.assertEqual(out, {"ok": True, "tools_ok": True, "detail": "pong", "provider_id": self.pid,
                               "provider_name": LOCAL, "model": GOOD, "override": False})
        self.assertEqual(S.timeline(self.db, self.program), [])
        self.assertEqual(self.hist(), [])
        self.assertEqual(self.run_rows(), [])

    async def test_override_is_what_gets_tested(self):
        self.override(" test ")
        # The provider itself is fine: that is why its own test passed.
        row = self.db.one("SELECT * FROM providers WHERE id=?", (self.pid,))
        self.assertTrue((await self.rt.test_provider(row))["ok"])
        out = await self.rt.test_program_model(self.program)
        self.assertEqual((out["ok"], out["tools_ok"], out["model"], out["override"]), (False, False, "test", True))
        self.assertTrue(out["detail"].startswith(OVERRIDE_TEXT), out["detail"])
        self.assertIn("model 'test' not found", out["detail"])
        self.assertNotIn("base URL", out["detail"])
        self.stub.default = only_has("test")
        out = await self.rt.test_program_model(self.program)
        self.assertTrue(out["ok"] and out["tools_ok"])
        self.assertEqual({r["model"] for r in self.stub.requests[-2:]}, {"test"})

    async def test_own_provider_goes_before_the_default(self):
        other = S.add_provider(self.db, self.stub.base_url, name="Other", model="other", is_default=0)
        self.db.x("UPDATE programs SET provider_id=? WHERE id=?", (other, self.program))
        out = await self.rt.test_program_model(self.program)
        self.assertEqual((out["provider_id"], out["provider_name"], out["model"]), (other, "Other", "other"))
        self.assertIn('The provider "Other" has no model called "other". Choose one it offers in '
                      "Settings > LLM Providers.", out["detail"])

    async def test_paused_program_no_provider_and_unknown_program(self):
        self.db.x("UPDATE programs SET paused=1 WHERE id=?", (self.program,))
        self.assertTrue((await self.rt.test_program_model(self.program))["ok"])
        self.db.x("DELETE FROM providers")
        out = await self.rt.test_program_model(self.program)
        self.assertEqual((out["ok"], out["provider_id"], out["model"]), (False, None, ""))
        self.assertIn("No LLM provider is configured", out["detail"])
        with self.assertRaises(LookupError):
            await self.rt.test_program_model(999)

    # -- the same explanation in a run --------------------------------------------------------
    def errors(self):
        return [m["content"] for m in S.timeline(self.db, self.program) if m["kind"] == "error"]

    async def test_run_with_a_wrong_override(self):
        self.override("test")
        await self.run_to_end()
        self.assertEqual(len(self.errors()), 1)
        self.assertTrue(self.errors()[0].startswith(OVERRIDE_TEXT), self.errors())
        self.assertEqual(self.run_rows()[0]["status"], "error")

    async def test_run_with_a_wrong_provider_model_and_with_a_wrong_url(self):
        self.stub.default = only_has("another")
        await self.run_to_end()
        self.assertTrue(self.errors()[0].startswith('The provider "%s" has no model called "%s".' % (LOCAL, GOOD)))
        self.db.x("UPDATE providers SET base_url=? WHERE id=?", (self.stub.base_url + "/wrong", self.pid))
        await self.run_to_end()
        self.assertIn("Check the base URL (it usually ends in /v1)", self.errors()[1])

    async def test_missing_model_while_condensing_keeps_the_transcript(self):
        self.override("test")
        self.db.x("UPDATE providers SET context_tokens=8000 WHERE id=?", (self.pid,))
        for i in range(30):
            self.db.x("INSERT INTO history(program_id, run_id, msg, created_at) VALUES(?,?,?,?)", (
                self.program, 0, json.dumps({"role": "assistant" if i % 2 else "user", "content": "word " * 400}), ""))
        await self.run_to_end()
        self.assertEqual(len(self.stub.requests), 1)
        self.assertFalse(self.stub.requests[0].get("tools"))            # it was the condense call
        self.assertTrue(self.errors()[0].startswith(OVERRIDE_TEXT), self.errors())
        self.assertEqual(len(self.hist()), 31)
        self.assertFalse(any(m.get("_summary") for m in self.hist()))


class HostNameTests(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_host_name_points_at_the_base_url(self):
        row = {"name": "Local", "base_url": "http://host:11434/v1", "model": "m"}
        with mock.patch("socket.getaddrinfo",
                        side_effect=socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")):
            out = await llm.test_provider(row, backoff_base=0.01)
        self.assertFalse(out["ok"])
        self.assertIn('The host name "host" cannot be found. Check the provider\'s base URL', out["detail"])
        self.assertIn("and that the grid has a network connection.", out["detail"])    # it may be only that

    async def test_refused_connection_gets_no_such_hint(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        out = await llm.test_provider({"base_url": "http://127.0.0.1:%d/v1" % port, "model": "m"}, backoff_base=0.01)
        self.assertIn("Cannot reach", out["detail"])
        self.assertNotIn("host name", out["detail"])


class RouteTests(unittest.IsolatedAsyncioTestCase):
    FIELDS = {"ok", "tools_ok", "detail", "latency_ms", "provider_id", "provider_name", "model", "override"}

    async def asyncSetUp(self):
        self.h = await F.Harness.start()
        self.addAsyncCleanup(self.h.close)
        self.program = await self.h.make_program()
        self.url = "/api/programs/%d/model-test" % self.program["id"]

    async def test_reply_and_errors(self):
        out = await self.h.call("POST", self.url, {})
        self.assertEqual(set(out), self.FIELDS)                         # and nothing else, such as a key
        self.assertTrue(out["ok"])
        self.h.runtime.fail["test_program_model"] = RuntimeError("endpoint unreachable")
        out = await self.h.call("POST", self.url, {})
        self.assertEqual(set(out), self.FIELDS)
        self.assertEqual((out["ok"], out["detail"], out["provider_id"]), (False, "endpoint unreachable", None))
        await self.h.call("POST", "/api/programs/999/model-test", {}, expect=404)

    async def test_needs_the_csrf_header_and_a_session(self):
        await self.h.call("POST", self.url, {}, headers={}, expect=403)
        self.h.client.session.cookie_jar.clear()
        await self.h.call("POST", self.url, {}, expect=401)
        self.assertNotIn("test_program_model", [c[0] for c in self.h.runtime.calls])

    async def test_with_the_real_runtime_and_no_provider(self):
        self.h.ctx.runtime = Runtime(self.h.ctx)
        self.addAsyncCleanup(self.h.ctx.runtime.close)
        out = await self.h.call("POST", self.url, {})
        self.assertEqual((out["ok"], out["provider_id"]), (False, None))
        self.assertIn("No LLM provider is configured", out["detail"])


if __name__ == "__main__":
    unittest.main()
