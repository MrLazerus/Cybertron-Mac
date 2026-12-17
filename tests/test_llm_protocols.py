"""Provider protocols: the Anthropic Messages translation layer (llm_anthropic.py), its use by
LLMClient and the runtime against the Anthropic mode of scripts/mock_llm.py, the OpenAI
``max_completion_tokens`` / ``temperature`` fallbacks, the ``protocol`` column migration and the
provider API field."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_runtime_support as S  # noqa: E402

from aiohttp import web  # noqa: E402

import mock_llm  # noqa: E402
from cybertron import llm, llm_anthropic as A  # noqa: E402
from cybertron.db import Database  # noqa: E402
from cybertron.llm import LLMClient, LLMError, ProviderConfig  # noqa: E402
from cybertron import runtime as runtime_module  # noqa: E402
from cybertron.runtime import Runtime, is_context_overflow  # noqa: E402

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
TOOLS = [{"type": "function", "function": {
    "name": "shell_exec", "description": "Run a command.",
    "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}}]


def provider(base_url, **over):
    row = {"id": 1, "name": "claude", "protocol": "anthropic", "base_url": base_url, "api_key": "sk-ant-test",
           "model": "mock-1", "headers": "{}", "verify_tls": 1, "vision": 1, "context_tokens": 200000,
           "max_output_tokens": 4096, "temperature": None, "extra_body": "{}"}
    row.update(over)
    return row


async def serve(testcase, app) -> str:
    """Run an aiohttp app on a free port for the test; returns ``http://127.0.0.1:<port>``."""
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    testcase.addAsyncCleanup(runner.cleanup)
    return "http://127.0.0.1:%d" % site._server.sockets[0].getsockname()[1]


def conversation():
    """What the runtime sends after two parallel tool calls with a screenshot (vision on)."""
    return [
        {"role": "system", "content": "You are Scout."},
        {"role": "user", "content": "first"},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "Looking.", "reasoning_content": "hmm", "tool_calls": [
            {"id": "call_a", "type": "function", "function": {"name": "shell_exec", "arguments": '{"command": "ls"}'}},
            {"id": "functions.shot:1", "type": "function", "function": {"name": "desktop_screenshot", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_a", "content": "file.txt"},
        {"role": "tool", "tool_call_id": "functions.shot:1", "content": "Screenshot taken."},
        {"role": "user", "content": [
            {"type": "text", "text": "Screenshot(s) from the tool call(s) above: desktop_screenshot."},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + PNG}}]},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "call_b", "type": "function", "function": {"name": "shell_exec", "arguments": '{"command": "pwd"}'}}]},
        {"role": "tool", "tool_call_id": "call_b", "content": ""},
        {"role": "user", "content": "thanks"},
    ]


# ---------------------------------------------------------------------------------------------
# request translation
# ---------------------------------------------------------------------------------------------

class RequestTranslationTests(unittest.TestCase):
    def test_full_conversation(self):
        system, messages = A.convert_messages(conversation())
        self.assertEqual(system, "You are Scout.")
        self.assertEqual([m["role"] for m in messages], ["user", "assistant", "user", "assistant", "user"])
        # consecutive user messages are merged
        self.assertEqual(messages[0]["content"], [{"type": "text", "text": "first"}, {"type": "text", "text": "second"}])
        # text + tool_use blocks; ids made valid; arguments parsed; reasoning never sent back
        self.assertEqual(messages[1]["content"], [
            {"type": "text", "text": "Looking."},
            {"type": "tool_use", "id": "call_a", "name": "shell_exec", "input": {"command": "ls"}},
            {"type": "tool_use", "id": "functions_shot_1", "name": "desktop_screenshot", "input": {}}])
        self.assertNotIn("hmm", json.dumps(messages))
        # both results in ONE user message, first, then the screenshot follow-up merged in
        self.assertEqual(messages[2]["content"], [
            {"type": "tool_result", "tool_use_id": "call_a", "content": "file.txt"},
            {"type": "tool_result", "tool_use_id": "functions_shot_1", "content": "Screenshot taken."},
            {"type": "text", "text": "Screenshot(s) from the tool call(s) above: desktop_screenshot."},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}])
        # empty assistant text is dropped (no empty text block), empty result has no content
        self.assertEqual(messages[3]["content"], [
            {"type": "tool_use", "id": "call_b", "name": "shell_exec", "input": {"command": "pwd"}}])
        self.assertEqual(messages[4]["content"], [{"type": "tool_result", "tool_use_id": "call_b"},
                                                  {"type": "text", "text": "thanks"}])
        body = A.build_body(model="m", messages=conversation(), tools=TOOLS, stream=True, max_tokens=100,
                            temperature=None, extra_body={})
        self.assertIsNone(mock_llm.validate_messages_body(body, A.API_VERSION))

    def test_edge_cases_still_make_a_valid_request(self):
        cases = {
            "empty": [],
            "only system": [{"role": "system", "content": "s"}],
            "starts with assistant": [{"role": "assistant", "content": "hi"}, {"role": "user", "content": "yo"}],
            "ends with assistant": [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}],
            "empty user + whitespace assistant": [
                {"role": "user", "content": ""}, {"role": "assistant", "content": "  \n"},
                {"role": "user", "content": [{"type": "text", "text": ""}]}, {"role": "user", "content": "real"}],
            "call without result": [
                {"role": "user", "content": "go"},
                {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "c1", "function": {"name": "shell_exec", "arguments": "{not json"}},
                    {"id": "c1", "function": {"name": "shell_exec", "arguments": "[1]"}}]},
                {"role": "user", "content": "never mind"}],
            "result without call": [
                {"role": "user", "content": "summary of earlier work"},
                {"role": "tool", "tool_call_id": "gone", "content": "old output"},
                {"role": "assistant", "content": "ok"}, {"role": "user", "content": "next"}],
            "results out of order and twice": [
                {"role": "user", "content": "go"},
                {"role": "assistant", "content": "", "tool_calls": [
                    {"id": "x", "function": {"name": "shell_exec", "arguments": "{}"}},
                    {"id": "y", "function": {"name": "shell_exec", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "y", "content": "second"},
                {"role": "tool", "tool_call_id": "x", "content": "first"},
                {"role": "tool", "tool_call_id": "x", "content": "again"}],
            "system in the middle": [
                {"role": "system", "content": "a"}, {"role": "system", "content": "b"},
                {"role": "user", "content": "q"}, {"role": "assistant", "content": "r"},
                {"role": "system", "content": "be brief"}],
        }
        for name, messages in cases.items():
            with self.subTest(name):
                body = A.build_body(model="m", messages=messages, tools=TOOLS, stream=False, max_tokens=None,
                                    temperature=None, extra_body={})
                self.assertIsNone(mock_llm.validate_messages_body(body, A.API_VERSION), body["messages"])
        _, out = A.convert_messages(cases["call without result"])
        self.assertEqual([b["input"] for b in out[1]["content"]], [{}, {}])
        self.assertEqual([b["id"] for b in out[1]["content"]], ["c1", "c1_2"])
        self.assertEqual(out[2]["content"][0], {"type": "tool_result", "tool_use_id": "c1",
                                               "content": A.MISSING_RESULT, "is_error": True})
        self.assertEqual(out[2]["content"][-1], {"type": "text", "text": "never mind"})
        _, out = A.convert_messages(cases["result without call"])
        self.assertIn("old output", out[0]["content"][1]["text"])
        self.assertNotIn("tool_result", json.dumps(out))
        _, out = A.convert_messages(cases["results out of order and twice"])
        self.assertEqual([(b["type"], b.get("tool_use_id")) for b in out[2]["content"]],
                         [("tool_result", "x"), ("tool_result", "y"), ("text", None)])
        system, out = A.convert_messages(cases["system in the middle"])
        self.assertEqual(system, "a\n\nb")
        self.assertEqual(out[-1], {"role": "user", "content": [
            {"type": "text", "text": "<system-reminder>\nbe brief\n</system-reminder>"}]})
        _, out = A.convert_messages(cases["ends with assistant"])
        self.assertEqual(out[-1], {"role": "user", "content": [{"type": "text", "text": A.CONTINUE_TEXT}]})

    def test_tool_ids_are_unique_across_the_whole_conversation(self):
        def turn(*ids):
            return [{"role": "assistant", "content": "", "tool_calls": [
                {"id": i, "function": {"name": "shell_exec", "arguments": "{}"}} for i in ids]}] + [
                {"role": "tool", "tool_call_id": i, "content": "out %d" % n} for n, i in enumerate(ids)]
        history = [{"role": "user", "content": "go"}] + turn("call_0") + turn("call_0", "call_0") + turn(
            "call_0_2", "call_0") + [{"role": "user", "content": "next"}]
        _, out = A.convert_messages(history)
        used = [[b["id"] for b in m["content"] if b["type"] == "tool_use"] for m in out if m["role"] == "assistant"]
        # an id that is somebody's own ("call_0_2") is not handed to a renamed call
        self.assertEqual(used, [["call_0"], ["call_0_3", "call_0_4"], ["call_0_2", "call_0_5"]])
        flat = [i for ids in used for i in ids]
        self.assertEqual(len(flat), len(set(flat)))
        answers = [[(b["tool_use_id"], b.get("content")) for b in m["content"] if b["type"] == "tool_result"]
                   for m in out if m["role"] == "user"]
        # every call keeps ITS result (matched in order), under the new id
        self.assertEqual(answers, [[], [("call_0", "out 0")], [("call_0_3", "out 0"), ("call_0_4", "out 1")],
                                   [("call_0_2", "out 0"), ("call_0_5", "out 1")]])
        self.assertNotIn(A.MISSING_RESULT, json.dumps(out))
        body = A.build_body(model="m", messages=history, tools=TOOLS, stream=False, max_tokens=None,
                            temperature=None, extra_body={})
        self.assertIsNone(mock_llm.validate_messages_body(body, A.API_VERSION))
        # the mock would catch the old behaviour (the same id in two turns)
        clash = json.loads(json.dumps(body))
        clash["messages"][3]["content"][0]["id"] = clash["messages"][4]["content"][0]["tool_use_id"] = "call_0"
        self.assertIn("must be unique", mock_llm.validate_messages_body(clash, A.API_VERSION))

    def test_images(self):
        parts = [{"type": "image_url", "image_url": {"url": "data:image/jpg;base64,QUJD"}},
                 {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
                 {"type": "image_url", "image_url": {"url": "data:image/tiff;base64,QUJD"}},
                 {"type": "image_url", "image_url": "data:image/webp;base64,QUJD"}]
        _, out = A.convert_messages([{"role": "user", "content": parts}])
        blocks = out[0]["content"]
        self.assertEqual(blocks[0]["source"], {"type": "base64", "media_type": "image/jpeg", "data": "QUJD"})
        self.assertEqual(blocks[1]["source"], {"type": "url", "url": "https://example.com/a.png"})
        self.assertEqual(blocks[2]["type"], "text")
        self.assertEqual(blocks[3]["source"]["media_type"], "image/webp")
        # a tool result that itself carries parts keeps its image inside the tool_result
        _, out = A.convert_messages([
            {"role": "user", "content": "go"},
            {"role": "assistant", "tool_calls": [{"id": "s", "function": {"name": "shot", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "s", "content": [
                {"type": "text", "text": "here"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64," + PNG}}]}])
        result = out[2]["content"][0]
        self.assertEqual([b["type"] for b in result["content"]], ["text", "image"])

    def test_tools(self):
        out = A.convert_tools(TOOLS + [{"type": "function"}, {"type": "function", "function": {"name": "bare"}},
                                       {"name": "native", "input_schema": {"type": "object"}}])
        self.assertEqual(out[0], {"name": "shell_exec", "description": "Run a command.",
                                  "input_schema": TOOLS[0]["function"]["parameters"]})
        self.assertEqual(out[1], {"name": "bare", "input_schema": {"type": "object", "properties": {}}})
        self.assertEqual([t["name"] for t in out], ["shell_exec", "bare", "native"])

    def test_body_fields(self):
        client = LLMClient(provider("https://api.anthropic.com/v1/", temperature=0.4, max_output_tokens=None,
                                    extra_body={"thinking": {"type": "adaptive", "display": "summarized"},
                                                "output_config": {"effort": "low"}, "messages": [], "system": "x"}))
        self.assertEqual(client.cfg.base_url, "https://api.anthropic.com")
        body = client.build_body(conversation(), TOOLS, None, True)
        self.assertEqual((body["model"], body["max_tokens"], body["stream"]), ("mock-1", A.DEFAULT_MAX_TOKENS_STREAM, True))
        self.assertEqual(body["system"], [{"type": "text", "text": "You are Scout.", "cache_control": {"type": "ephemeral"}}])
        self.assertEqual(body["thinking"], {"type": "adaptive", "display": "summarized"})
        self.assertEqual(body["output_config"], {"effort": "low"})
        self.assertEqual(body["tools"][0]["name"], "shell_exec")
        self.assertEqual(len(body["messages"]), 5)
        # the default API version refuses sampling parameters on every model
        self.assertNotIn("temperature", body)
        self.assertNotIn("stream_options", body)
        plain = client.build_body([{"role": "user", "content": "hi"}], None, "other", False, max_tokens=50)
        self.assertEqual((plain["model"], plain["max_tokens"], plain["stream"]), ("other", 50, False))
        self.assertEqual(plain["max_tokens"] and "system" in plain or "tools" in plain, False)
        self.assertEqual(LLMClient(provider("", max_output_tokens=None)).build_body([], None, None, False)["max_tokens"],
                         A.DEFAULT_MAX_TOKENS)

        old = LLMClient(provider("", temperature=1.7, headers={"Anthropic-Version": "2023-06-01"},
                                 extra_body={"cache_control": False}))
        body = old.build_body(conversation(), None, None, True)
        self.assertEqual(body["temperature"], 1.0)                  # the API's range ends at 1
        self.assertEqual(body["system"], [{"type": "text", "text": "You are Scout."}])
        self.assertNotIn("cache_control", body)
        old.quirks.add(llm.QUIRK_NO_TEMPERATURE)
        self.assertNotIn("temperature", old.build_body(conversation(), None, None, True))

    def test_headers_and_urls(self):
        for url in ("", "https://api.anthropic.com", "https://api.anthropic.com/", "https://api.anthropic.com/v1",
                    "https://api.anthropic.com/v1/"):
            self.assertEqual(ProviderConfig.from_row(provider(url)).base_url, "https://api.anthropic.com")
        self.assertEqual(ProviderConfig.from_row(provider("http://gw.local:4000/anthropic/v1")).base_url,
                         "http://gw.local:4000/anthropic")
        self.assertEqual(ProviderConfig.from_row(provider("http://x/v1", protocol="openai")).base_url, "http://x/v1")
        self.assertEqual(ProviderConfig.from_row(provider("http://x/v1", protocol="bogus")).protocol, "openai")
        self.assertEqual(ProviderConfig.from_row({"base_url": "http://x/v1"}).protocol, "openai")
        headers = LLMClient(provider("", headers={"X-Tenant": "grid"}))._headers(True)
        self.assertEqual((headers["x-api-key"], headers["anthropic-version"], headers["X-Tenant"]),
                         ("sk-ant-test", "2026-10-21", "grid"))
        self.assertNotIn("Authorization", headers)
        gateway = LLMClient(provider("", headers={"Authorization": "Bearer tok", "Anthropic-Version": "2023-06-01"}))
        headers = gateway._headers(False)
        self.assertEqual({k.lower(): v for k, v in headers.items() if k.lower() != "content-type" and k != "Accept"},
                         {"authorization": "Bearer tok", "anthropic-version": "2023-06-01"})
        self.assertNotIn("x-api-key", LLMClient(provider("", api_key=""))._headers(False))


# ---------------------------------------------------------------------------------------------
# response translation
# ---------------------------------------------------------------------------------------------

def feed(events, on_delta=None):
    acc = A.MessageAccumulator(on_delta)
    for event in events:
        acc.chunk(event)
    return acc


class ResponseTranslationTests(unittest.TestCase):
    def test_stream_events(self):
        deltas = []
        acc = feed([
            {"type": "message_start", "message": {"model": "claude-x", "usage": {
                "input_tokens": 10, "cache_creation_input_tokens": 200, "cache_read_input_tokens": 3000, "output_tokens": 1}}},
            {"type": "ping"},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Let me "}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "think."}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "EqQB"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "On "}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "it."}},
            {"type": "content_block_stop", "index": 1},
            {"type": "content_block_start", "index": 2, "content_block": {"type": "thinking", "thinking": ""}},
            {"type": "content_block_delta", "index": 2, "delta": {"type": "thinking_delta", "thinking": "Next: ls."}},
            {"type": "content_block_start", "index": 3, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "shell_exec", "input": {}}},
            {"type": "content_block_start", "index": 4, "content_block": {"type": "tool_use", "id": "toolu_2", "name": "noargs", "input": {}}},
            {"type": "content_block_delta", "index": 3, "delta": {"type": "input_json_delta", "partial_json": ""}},
            {"type": "content_block_delta", "index": 3, "delta": {"type": "input_json_delta", "partial_json": '{"comm'}},
            {"type": "content_block_delta", "index": 3, "delta": {"type": "input_json_delta", "partial_json": 'and": "ls"}'}},
            {"type": "some_future_event", "x": 1},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None}, "usage": {"output_tokens": 42}},
        ], lambda kind, text: deltas.append((kind, text)))
        self.assertFalse(acc.done)
        acc.chunk({"type": "message_stop"})
        self.assertTrue(acc.done)
        result = acc.result()
        self.assertEqual((result.content, result.reasoning), ("On it.", "Let me think.\n\nNext: ls."))
        self.assertEqual(result.tool_calls, [{"id": "toolu_1", "name": "shell_exec", "arguments": '{"command": "ls"}'},
                                             {"id": "toolu_2", "name": "noargs", "arguments": "{}"}])
        self.assertEqual((result.finish_reason, result.model, result.reasoning_native), ("tool_calls", "claude-x", False))
        self.assertEqual(result.usage, {"prompt_tokens": 3210, "completion_tokens": 42,
                                        "cache_creation_input_tokens": 200, "cache_read_input_tokens": 3000})
        self.assertEqual("".join(t for k, t in deltas if k == "content"), "On it.")
        self.assertEqual("".join(t for k, t in deltas if k == "reasoning"), "Let me think.\n\nNext: ls.")

    def test_whole_message_and_stop_reasons(self):
        acc = feed([{"type": "message", "model": "m", "stop_reason": "tool_use", "content": [
            {"type": "thinking", "thinking": "", "signature": "s"}, {"type": "redacted_thinking", "data": "x"},
            {"type": "text", "text": "Hello"},
            {"type": "tool_use", "id": "t1", "name": "ping", "input": {"value": "ok"}}],
            "usage": {"input_tokens": 5, "output_tokens": 9}}])
        result = acc.result()
        self.assertEqual((result.content, result.reasoning, result.finish_reason), ("Hello", "", "tool_calls"))
        self.assertEqual(json.loads(result.tool_calls[0]["arguments"]), {"value": "ok"})
        self.assertEqual(result.usage, {"prompt_tokens": 5, "completion_tokens": 9})
        for stop, finish in (("end_turn", "stop"), ("stop_sequence", "stop"), ("pause_turn", "stop"),
                             ("max_tokens", "length"), ("model_context_window_exceeded", llm.FINISH_CONTEXT),
                             ("something_new", "something_new")):
            result = feed([{"type": "message", "content": [{"type": "text", "text": "x"}], "stop_reason": stop}]).result()
            self.assertEqual(result.finish_reason, finish, stop)
        self.assertEqual(feed([{"type": "message", "content": []}]).result().usage, {})

    def test_cut_off_tool_call_keeps_the_partial_json(self):
        result = feed([
            {"type": "message_start", "message": {}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "no start event"}},
            {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "t", "name": "file_write"}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"path": "/x", "content": "aaa'}},
            {"type": "message_delta", "delta": {"stop_reason": "max_tokens"}, "usage": {"output_tokens": 4096}},
        ]).result()
        self.assertEqual((result.content, result.finish_reason), ("no start event", "length"))
        self.assertEqual(result.tool_calls[0]["arguments"], '{"path": "/x", "content": "aaa')

    def test_stream_that_ends_without_a_stop_reason_is_not_a_reply(self):
        start = [{"type": "message_start", "message": {"usage": {"input_tokens": 3, "output_tokens": 1}}},
                 {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                 {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "The answer is half"}}]
        tool = [{"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "shell"}},
                {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"cmd": "ls'}}]
        for events in (start, start + tool, start + [{"type": "content_block_stop", "index": 0}, {"type": "ping"}]):
            acc = feed(events)
            self.assertTrue(acc.saw_chunk)
            with self.assertRaises(LLMError) as caught:
                acc.result()
            self.assertIn("ended before the reply was complete", str(caught.exception))
            self.assertTrue(caught.exception.retryable)
        # message_delta without message_stop is complete; so is a lax server's bare message_stop
        done = feed(start + [{"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 4}}])
        self.assertEqual((done.result().finish_reason, done.result().content, done.done), ("stop", "The answer is half", False))
        self.assertEqual(done.result().usage["completion_tokens"], 4)
        lax = feed(start + tool + [{"type": "message_stop"}]).result()
        self.assertEqual((lax.finish_reason, lax.tool_calls[0]["arguments"]), ("tool_calls", '{"cmd": "ls'))
        # one whole JSON message from a server that leaves stop_reason out stays accepted
        self.assertEqual(feed([{"type": "message", "content": [{"type": "text", "text": "x"}]}]).result().finish_reason, "stop")

    def test_refusal_and_stream_errors(self):
        acc = feed([{"type": "message_start", "message": {}},
                    {"type": "message_delta", "delta": {"stop_reason": "refusal", "stop_details": {
                        "type": "refusal", "category": "cyber", "explanation": "declined"}}}])
        with self.assertRaises(LLMError) as caught:
            acc.result()
        self.assertIn("refusal: cyber declined", str(caught.exception))
        self.assertFalse(caught.exception.retryable)
        for kind, retryable in (("overloaded_error", True), ("api_error", True), ("invalid_request_error", False)):
            with self.assertRaises(LLMError) as caught:
                feed([{"type": "error", "error": {"type": kind, "message": "Overloaded"}}])
            self.assertEqual(caught.exception.retryable, retryable)
            self.assertIn("Overloaded", str(caught.exception))
        with self.assertRaises(LLMError) as caught:
            feed([{"type": "error", "error": {"type": "invalid_request_error",
                                              "message": "prompt is too long: 250000 tokens > 200000 maximum"}}])
        self.assertTrue(is_context_overflow(caught.exception))


# ---------------------------------------------------------------------------------------------
# client against the Anthropic mode of mock_llm
# ---------------------------------------------------------------------------------------------

class AnthropicClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = mock_llm.create_app("sk-ant-test")
        self.root = await serve(self, self.app)
        self.records = self.app[mock_llm.K_REQUESTS]

    def client(self, **over):
        kwargs = {"backoff_base": 0.01}
        kwargs.update(over.pop("client", {}))
        return LLMClient(provider(over.pop("base_url", self.root + "/v1"), **over), **kwargs)

    async def test_stream_thinking_text_and_tool_round_trip(self):
        script = '!think Let me check the shell first.\n!tool shell_exec {"command": "echo héllo"}\n!say All done.'
        messages = [{"role": "system", "content": "You are Scout."}, {"role": "user", "content": script}]
        deltas = []
        result = await self.client().chat(messages, tools=TOOLS, on_delta=lambda k, t: deltas.append((k, t)))
        self.assertEqual((result.content, result.reasoning, result.finish_reason),
                         ("", "Let me check the shell first.", "tool_calls"))
        (call,) = result.tool_calls
        self.assertEqual((call["name"], json.loads(call["arguments"])), ("shell_exec", {"command": "echo héllo"}))
        self.assertTrue(call["id"].startswith("toolu_"))
        self.assertGreater(len([d for d in deltas if d[0] == "reasoning"]), 1)
        self.assertGreater(result.usage["prompt_tokens"], 0)
        record = self.records[0]
        self.assertEqual((record["path"], record["x_api_key"], record["anthropic_version"], record["authorization"]),
                         ("/v1/messages", "sk-ant-test", "2026-10-21", ""))
        self.assertTrue(record["body"]["stream"])
        self.assertEqual(record["body"]["system"][0]["text"], "You are Scout.")

        messages += [{"role": "assistant", "content": "", "tool_calls": [
            {"id": call["id"], "type": "function", "function": {"name": call["name"], "arguments": call["arguments"]}}]},
            {"role": "tool", "tool_call_id": call["id"], "content": "héllo"}]
        result = await self.client().chat(messages, tools=TOOLS)
        self.assertEqual((result.content, result.tool_calls, result.finish_reason), ("All done.", [], "stop"))
        sent = self.records[1]["body"]["messages"]
        self.assertEqual(sent[1]["content"][0]["type"], "tool_use")
        self.assertEqual(sent[2]["content"], [{"type": "tool_result", "tool_use_id": call["id"], "content": "héllo"}])

    async def test_non_streaming_and_parallel_calls(self):
        script = '!think plan\n!parallel\n!tool shell_exec {"command": "a"}\n!tool shell_exec {"command": "b"}'
        deltas = []
        result = await self.client().chat([{"role": "user", "content": script}], tools=TOOLS, stream=False,
                                          on_delta=lambda k, t: deltas.append(k))
        self.assertFalse(self.records[0]["body"]["stream"])
        self.assertEqual([json.loads(c["arguments"])["command"] for c in result.tool_calls], ["a", "b"])
        self.assertEqual((result.reasoning, deltas), ("plan", ["reasoning"]))
        self.assertEqual(len({c["id"] for c in result.tool_calls}), 2)

    async def test_malformed_tool_arguments_reach_the_caller_verbatim(self):
        result = await self.client().chat([{"role": "user", "content": '!toolraw shell_exec {"command": '}], tools=TOOLS)
        self.assertEqual(result.tool_calls[0]["arguments"], '{"command":')

    async def test_images_are_sent_as_image_blocks(self):
        await self.client().chat(conversation(), tools=TOOLS + [
            {"type": "function", "function": {"name": "desktop_screenshot", "parameters": {"type": "object"}}}])
        blocks = self.records[0]["body"]["messages"][2]["content"]
        self.assertEqual([b["type"] for b in blocks], ["tool_result", "tool_result", "text", "image"])
        self.assertEqual(blocks[3]["source"], {"type": "base64", "media_type": "image/png", "data": PNG})

    async def test_overloaded_and_rate_limit_are_retried(self):
        result = await self.client().chat([{"role": "user", "content": "!error 529 2\n!say recovered"}])
        self.assertEqual(result.content, "recovered")
        self.assertEqual(len(self.records), 3)
        with self.assertRaises(LLMError) as caught:
            await self.client().chat([{"role": "user", "content": "!error 529 9\n!say never"}])
        self.assertEqual((caught.exception.status, caught.exception.retryable), (529, True))
        self.assertIn("scripted failure", str(caught.exception))
        self.assertEqual(len(self.records), 6)
        await self.client().chat([{"role": "user", "content": "!error 429\n!say ok"}])
        self.assertEqual(len(self.records), 8)

    async def test_bad_key_and_bad_request_are_not_retried(self):
        with self.assertRaises(LLMError) as caught:
            await self.client(api_key="wrong").chat([{"role": "user", "content": "hi"}])
        self.assertEqual(caught.exception.status, 401)
        self.assertIn("API key", str(caught.exception))
        # a chat-completions field left in extra_body is refused like on the real API, once
        with self.assertRaises(LLMError) as caught:
            await self.client(extra_body={"reasoning_effort": "high"}).chat([{"role": "user", "content": "hi"}])
        self.assertEqual(caught.exception.status, 400)
        self.assertIn("reasoning_effort: Extra inputs are not permitted", str(caught.exception))
        self.assertIn("remove it from the provider's extra body", str(caught.exception))
        self.assertEqual(len(self.records), 2)

    async def test_sampling_fields_from_extra_body_are_left_out_on_the_current_version(self):
        extra = {"temperature": 0.3, "top_p": 0.5, "top_k": 5, "output_config": {"effort": "low"}}
        client = self.client(extra_body=extra)
        self.assertEqual((await client.chat([{"role": "user", "content": "!say hi"}])).content, "hi")
        (record,) = self.records                    # one request: nothing had to be learnt from a 400
        self.assertEqual([k for k in A.SAMPLING_FIELDS if k in record["body"]], [])
        self.assertEqual(record["body"]["output_config"], {"effort": "low"})
        self.assertEqual(client.quirks, set())
        old = self.client(extra_body=extra, headers={"anthropic-version": "2023-06-01"})
        await old.chat([{"role": "user", "content": "!say hi"}])
        self.assertEqual((self.records[1]["body"]["temperature"], self.records[1]["body"]["top_p"]), (0.3, 0.5))

    async def test_placeholder_model_is_no_model(self):
        self.assertEqual(ProviderConfig.from_row(provider(self.root, model=llm.MODEL_UNSET)).model, "")
        with self.assertRaises(LLMError) as caught:
            await self.client(model=llm.MODEL_UNSET).chat([{"role": "user", "content": "hi"}])
        self.assertEqual(str(caught.exception), llm.NO_MODEL)
        with self.assertRaises(LLMError):
            await self.client().chat([{"role": "user", "content": "hi"}], model=llm.MODEL_UNSET)
        out = await llm.test_provider(provider(self.root, model=llm.MODEL_UNSET), backoff_base=0.01)
        self.assertEqual((out["ok"], out["detail"]), (False, llm.NO_MODEL))
        self.assertEqual(self.records, [])                       # the placeholder was never sent
        # a program's own model still works on such a provider, and the list can be asked
        self.assertEqual((await self.client(model=llm.MODEL_UNSET).chat(
            [{"role": "user", "content": "!say hi"}], model="mock-1")).content, "hi")
        self.assertEqual(await llm.list_models(provider(self.root, model=llm.MODEL_UNSET)), ["mock-1"])

    async def test_temperature_follows_the_api_version(self):
        await self.client(temperature=0.3).chat([{"role": "user", "content": "hi"}])
        self.assertNotIn("temperature", self.records[0]["body"])
        await self.client(temperature=0.3, headers={"anthropic-version": "2023-06-01"}).chat([{"role": "user", "content": "hi"}])
        self.assertEqual((self.records[1]["body"]["temperature"], self.records[1]["anthropic_version"]), (0.3, "2023-06-01"))

    async def test_provider_test_and_model_list(self):
        out = await llm.test_provider(provider(self.root), backoff_base=0.01)
        self.assertEqual((out["ok"], out["tools_ok"]), (True, True))
        self.assertIn("pong", out["detail"])
        self.assertEqual(self.records[1]["body"]["tools"][0]["name"], "ping")
        self.assertEqual(self.records[1]["body"]["tools"][0]["input_schema"]["required"], ["value"])
        self.assertEqual(await llm.list_models(provider(self.root + "/v1/")), ["mock-1"])
        self.assertEqual(await llm.list_models(provider(self.root, api_key="wrong")), [])
        out = await llm.test_provider(provider(self.root, api_key="wrong"), backoff_base=0.01)
        self.assertEqual((out["ok"], out["tools_ok"]), (False, False))
        self.assertIn("401", out["detail"])


class AnthropicWireTests(unittest.IsolatedAsyncioTestCase):
    """Things the mock does not script: raw responses from a hand-made endpoint."""

    async def asyncSetUp(self):
        self.replies: list = []
        self.seen: list[dict] = []
        self.model_queries: list[dict] = []
        app = web.Application()
        app.router.add_post("/v1/messages", self._messages)
        app.router.add_get("/v1/models", self._models)
        self.root = await serve(self, app)

    async def _messages(self, request):
        self.seen.append(await request.json())
        status, payload = self.replies.pop(0)
        if isinstance(payload, bytes):
            return web.Response(status=status, body=payload, content_type="text/event-stream")
        return web.json_response(payload, status=status)

    async def _models(self, request):
        self.model_queries.append(dict(request.query))
        if request.query.get("after_id") == "claude-b":
            return web.json_response({"data": [{"id": "claude-a"}], "has_more": False, "last_id": "claude-a"})
        return web.json_response({"data": [{"id": "claude-c"}, {"id": "claude-b"}], "has_more": True, "last_id": "claude-b"})

    def client(self, **over):
        return LLMClient(provider(self.root, **over), backoff_base=0.01)

    @staticmethod
    def sse(*events) -> bytes:
        return b"".join(("event: %s\r\ndata: %s\r\n\r\n" % (e["type"], json.dumps(e))).encode() for e in events)

    async def test_context_overflow_is_recognised_by_the_runtime(self):
        self.replies += [(400, {"type": "error", "error": {
            "type": "invalid_request_error", "message": "prompt is too long: 214315 tokens > 200000 maximum"}}),
            (413, {"type": "error", "error": {"type": "request_too_large", "message": "Request exceeds the maximum size"}}),
            (400, {"type": "error", "error": {"type": "invalid_request_error", "message": "messages: roles must alternate"}})]
        verdicts = []
        for _ in range(3):
            with self.assertRaises(LLMError) as caught:
                await self.client().chat([{"role": "user", "content": "hi"}])
            verdicts.append(is_context_overflow(caught.exception))
        self.assertEqual(verdicts, [True, True, False])
        self.assertEqual(len(self.seen), 3)

    async def test_error_event_before_any_text_is_retried_after_text_it_is_not(self):
        ok = self.sse({"type": "message_start", "message": {"usage": {"input_tokens": 3}}},
                      {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                      {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "fine"}},
                      {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}},
                      {"type": "message_stop"})
        overloaded = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
        self.replies += [(200, self.sse({"type": "message_start", "message": {}}, overloaded)), (200, ok)]
        result = await self.client().chat([{"role": "user", "content": "hi"}])
        self.assertEqual((result.content, result.usage), ("fine", {"prompt_tokens": 3, "completion_tokens": 1}))
        self.assertEqual(len(self.seen), 2)
        self.replies += [(200, ok[:ok.index(b"event: message_delta")] + self.sse(overloaded)), (200, ok)]
        with self.assertRaises(LLMError):
            await self.client().chat([{"role": "user", "content": "hi"}])
        self.assertEqual(len(self.seen), 3)

    async def test_stream_closed_cleanly_half_way_is_retried_or_an_error_never_a_reply(self):
        head = self.sse({"type": "message_start", "message": {"usage": {"input_tokens": 3, "output_tokens": 1}}},
                        {"type": "ping"})
        text = self.sse({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "The answer is half"}})
        call = self.sse({"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "shell_exec"}},
                        {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '{"command": "ls'}})
        end = self.sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}},
                       {"type": "message_stop"})
        # nothing shown yet: tried again, like a dropped connection
        self.replies += [(200, head), (200, head + call), (200, head + text + end)]
        result = await self.client().chat([{"role": "user", "content": "hi"}], tools=TOOLS)
        self.assertEqual((result.content, result.finish_reason, result.tool_calls), ("The answer is half", "stop", []))
        self.assertEqual(len(self.seen), 3)
        # text already went to the caller: no retry, and no half answer passed off as finished
        deltas = []
        self.replies += [(200, head + text), (200, head + text + end)]
        with self.assertRaises(LLMError) as caught:
            await self.client().chat([{"role": "user", "content": "hi"}], on_delta=lambda k, t: deltas.append(t))
        self.assertIn("ended before the reply was complete", str(caught.exception))
        self.assertEqual((len(self.seen), deltas), (4, ["The answer is half"]))
        self.replies.clear()
        # a half tool call is never handed to the runtime, however often it happens
        self.replies += [(200, head + call)] * 3
        with self.assertRaises(LLMError):
            await self.client().chat([{"role": "user", "content": "hi"}], tools=TOOLS)
        self.assertEqual(len(self.seen), 7)

    async def test_unsupported_temperature_is_dropped_and_remembered(self):
        refusal = (400, {"type": "error", "error": {"type": "invalid_request_error",
                                                    "message": "`temperature` is not supported for this model."}})
        ok = (200, {"type": "message", "content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn"})
        self.replies += [refusal, ok, ok]
        quirks: set[str] = set()
        client = LLMClient(provider(self.root, temperature=0.2, headers={"anthropic-version": "2023-06-01"}),
                           backoff_base=0.01, quirks=quirks)
        self.assertEqual((await client.chat([{"role": "user", "content": "hi"}], stream=False)).content, "hi")
        self.assertEqual([("temperature" in body) for body in self.seen], [True, False])
        self.assertEqual(quirks, {llm.QUIRK_NO_TEMPERATURE})
        again = LLMClient(provider(self.root, temperature=0.2, headers={"anthropic-version": "2023-06-01"}), quirks=quirks)
        await again.chat([{"role": "user", "content": "hi"}], stream=False)
        self.assertNotIn("temperature", self.seen[2])

    async def test_model_list_follows_pagination(self):
        self.assertEqual(await llm.list_models(provider(self.root)), ["claude-a", "claude-b", "claude-c"])
        self.assertEqual(self.model_queries, [{"limit": "1000"}, {"limit": "1000", "after_id": "claude-b"}])


# ---------------------------------------------------------------------------------------------
# the runtime on the anthropic protocol
# ---------------------------------------------------------------------------------------------

class AnthropicRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = mock_llm.create_app()
        self.root = await serve(self, self.app)
        self.records = self.app[mock_llm.K_REQUESTS]
        self.ctx = S.make_ctx()
        self.db = self.ctx.db
        self.pid = S.add_provider(self.db, self.root, protocol="anthropic", model="mock-1", vision=1,
                                  api_key="sk-ant-test")
        self.program = S.add_program(self.db)
        self.rt = Runtime(self.ctx)
        self.rt.llm_backoff = 0.01
        self.ctx.runtime = self.rt
        await self.rt.start()
        self.addAsyncCleanup(self.rt.close)

    async def run_to_end(self, text):
        await self.rt.submit(self.program, text)

        def quiet():
            state = self.rt._states.get(self.program)
            return (state is not None and state.run_id is None and not state.queue
                    and (state.worker is None or state.worker.done()))
        await S.wait_until(quiet, 10)

    async def test_tool_round_trip_with_screenshot(self):
        self.ctx.programd.handlers["shell_exec"] = {"ok": True, "text": "exit code 0\nhi", "images": [], "meta": {}}
        self.ctx.programd.handlers["desktop_screenshot"] = {
            "ok": True, "text": "Screenshot 1x1.", "images": [{"mime": "image/png", "b64": PNG}], "meta": {}}
        await self.run_to_end('!think Shell first.\n!tool shell_exec {"command": "echo hi"}\n'
                              '!parallel\n!tool desktop_screenshot {}\n!tool shell_exec {"command": "pwd"}\n'
                              '!say Finished both steps.')
        run = self.db.one("SELECT * FROM runs WHERE program_id=?", (self.program,))
        self.assertEqual((run["status"], run["error"], run["steps"]), ("done", None, 3))
        self.assertGreater(run["prompt_tokens"], 0)
        self.assertEqual(self.ctx.programd.names(), ["shell_exec", "desktop_screenshot", "shell_exec"])
        self.assertEqual([r["path"] for r in self.records], ["/v1/messages"] * 3)
        timeline = S.timeline(self.db, self.program)
        self.assertEqual(timeline[-1]["content"], "Finished both steps.")
        self.assertEqual(next(m for m in timeline if m["role"] == "assistant")["reasoning"], "Shell first.")
        # thinking is shown but not stored for echoing, and never sent back
        S.assert_valid_transcript(S.history(self.db, self.program))
        self.assertFalse(any("reasoning_content" in m for m in S.history(self.db, self.program)))
        last = self.records[-1]["body"]
        self.assertNotIn("thinking", json.dumps(last["messages"]))
        self.assertEqual([m["role"] for m in last["messages"]], ["user", "assistant", "user", "assistant", "user"])
        self.assertEqual([b["type"] for b in last["messages"][4]["content"]],
                         ["tool_result", "tool_result", "text", "image"])
        self.assertIn("exit code 0", json.dumps(last["messages"][2]["content"]))
        self.assertEqual(last["system"][0]["cache_control"], {"type": "ephemeral"})
        self.assertIn("shell_exec", [t["name"] for t in last["tools"]])
        self.assertTrue(all("input_schema" in t for t in last["tools"]))
        self.assertEqual(last["max_tokens"], 4096)

    async def test_second_run_and_provider_error(self):
        await self.run_to_end("!say one")
        await self.run_to_end("!say two")
        self.assertEqual(S.timeline(self.db, self.program)[-1]["content"], "two")
        self.assertEqual([m["role"] for m in self.records[-1]["body"]["messages"]], ["user", "assistant", "user"])
        await self.run_to_end("!error 529 5\n!say three")
        runs = self.db.q("SELECT status, error FROM runs WHERE program_id=? ORDER BY id", (self.program,))
        self.assertEqual([r["status"] for r in runs], ["done", "done", "error"])
        self.assertIn("529", runs[2]["error"])
        self.assertEqual(len(self.records), 5)              # 2 + three tries
        self.assertIsNone(mock_llm.validate_messages_body(self.records[-1]["body"], "2026-10-21"))


class ContextWindowStopTests(unittest.IsolatedAsyncioTestCase):
    """stop_reason model_context_window_exceeded: condense, do not blame the output limit."""

    async def asyncSetUp(self):
        self.replies: list[dict] = []
        self.seen: list[dict] = []
        app = web.Application()
        app.router.add_post("/v1/messages", self._messages)
        self.root = await serve(self, app)
        self.ctx = S.make_ctx()
        self.db = self.ctx.db
        # the mistake that leads here: a context size far above the model's real window
        self.pid = S.add_provider(self.db, self.root, protocol="anthropic", model="small-window", api_key="k",
                                  context_tokens=1000000, max_output_tokens=64000)
        self.program = S.add_program(self.db)
        self.rt = Runtime(self.ctx)
        self.rt.llm_backoff = 0.01
        self.ctx.runtime = self.rt
        await self.rt.start()
        self.addAsyncCleanup(self.rt.close)
        self.forced: list[bool] = []
        real = self.rt._compact_if_needed

        async def spy(*args, force=False, **kwargs):
            self.forced.append(force)
            return await real(*args, force=force, **kwargs)
        self.rt._compact_if_needed = spy

    async def _messages(self, request):
        self.seen.append(await request.json())
        return web.json_response(self.replies.pop(0) if self.replies else self.message([{"type": "text", "text": "ok"}]))

    @staticmethod
    def message(content, stop="end_turn"):
        return {"type": "message", "role": "assistant", "model": "small-window", "content": content,
                "stop_reason": stop, "usage": {"input_tokens": 150000, "output_tokens": 10}}

    async def run_to_end(self, text):
        await self.rt.submit(self.program, text)

        def quiet():
            state = self.rt._states.get(self.program)
            return (state is not None and state.run_id is None and not state.queue
                    and (state.worker is None or state.worker.done()))
        await S.wait_until(quiet, 10)

    def notices(self):
        return [m["content"] for m in S.timeline(self.db, self.program) if m["kind"] == "notice"]

    async def test_cut_off_text_reply_names_the_window_and_the_next_call_condenses(self):
        self.replies.append(self.message([{"type": "text", "text": "Half an ans"}], "model_context_window_exceeded"))
        await self.run_to_end("question")
        (notice,) = self.notices()
        self.assertIn("filled the model's context window", notice)
        self.assertNotIn("max output tokens", notice)
        self.assertEqual(self.db.one("SELECT status FROM runs WHERE program_id=?", (self.program,))["status"], "done")
        self.assertEqual((self.forced, self.rt._context_full), ([False], {self.program}))
        self.assertGreater(max(self.rt._token_ratio.values()), 1.0)     # the estimate was corrected
        await self.run_to_end("continue")
        self.assertEqual((self.forced, self.rt._context_full), ([False, True], set()))
        await self.run_to_end("more")
        self.assertEqual(self.forced, [False, True, False])

    async def test_cut_off_tool_call_gets_its_own_text_and_the_run_stops_with_the_right_advice(self):
        cut = self.message([{"type": "tool_use", "id": "toolu_1", "name": "shell_exec", "input": {}}],
                           "model_context_window_exceeded")
        partial = {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta",
                                                                        "partial_json": '{"command": "ec'}}
        result = feed([{"type": "message_start", "message": {}},
                       {"type": "content_block_start", "index": 0, "content_block": cut["content"][0]}, partial,
                       {"type": "message_delta", "delta": {"stop_reason": "model_context_window_exceeded"}}]).result()
        self.assertEqual((result.finish_reason, result.tool_calls[0]["arguments"]), (llm.FINISH_CONTEXT, '{"command": "ec'))
        (call,) = self.rt._record_assistant(self.program, 0, result)
        self.assertEqual((call["truncated"], call["parse_error"]), (True, runtime_module.CONTEXT_CALL))
        self.assertNotIn("output-token limit", call["parse_error"])
        self.db.x("DELETE FROM history WHERE program_id=?", (self.program,))
        self.db.x("DELETE FROM messages WHERE program_id=?", (self.program,))

        original = self.rt._record_assistant

        def record(program_id, run_id, res):        # the JSON endpoint cannot send half a call: cut it here
            for raw in res.tool_calls:
                raw["arguments"] = '{"command": "ec'
            return original(program_id, run_id, res)
        self.rt._record_assistant = record
        self.replies += [cut, cut, cut]
        await self.run_to_end("write a big file")
        run = self.db.one("SELECT status, error, steps FROM runs WHERE program_id=?", (self.program,))
        self.assertEqual((run["status"], run["steps"]), ("error", 3))
        self.assertIn("context window", run["error"])
        self.assertIn("context tokens (1000000)", run["error"])
        self.assertNotIn("Raise max output tokens", run["error"])
        self.assertEqual(self.forced, [False, True, True])              # condensed before each further step
        self.assertEqual(self.ctx.programd.names(), [])                     # nothing ran
        tools = [m for m in S.history(self.db, self.program) if m["role"] == "tool"]
        self.assertEqual([m["content"] for m in tools], [runtime_module.CONTEXT_CALL] * 3)

    async def test_output_limit_keeps_its_own_wording(self):
        self.replies.append(self.message([{"type": "text", "text": "Half an ans"}], "max_tokens"))
        await self.run_to_end("question")
        (notice,) = self.notices()
        self.assertIn("output limit", notice)
        self.assertEqual((self.forced, self.rt._context_full), ([False], set()))


# ---------------------------------------------------------------------------------------------
# OpenAI protocol: max_completion_tokens / temperature
# ---------------------------------------------------------------------------------------------

def openai_provider(base_url, **over):
    return provider(base_url, protocol="openai", name="openai", api_key="", **over)


class OpenAIQuirkTests(unittest.IsolatedAsyncioTestCase):
    async def start(self, **strict):
        self.app = mock_llm.create_app(**strict)
        self.base = await serve(self, self.app) + "/v1"
        self.records = self.app[mock_llm.K_REQUESTS]

    def bodies(self):
        return [r["body"] for r in self.records]

    async def test_max_tokens_falls_back_to_max_completion_tokens_once(self):
        await self.start(reject_max_tokens=True)
        quirks: set[str] = set()
        client = LLMClient(openai_provider(self.base), backoff_base=0.01, quirks=quirks)
        self.assertEqual((await client.chat([{"role": "user", "content": "!say hi"}])).content, "hi")
        first, second = self.bodies()
        self.assertEqual((first.get("max_tokens"), first.get("max_completion_tokens")), (4096, None))
        self.assertEqual((second.get("max_tokens"), second.get("max_completion_tokens")), (None, 4096))
        self.assertEqual(quirks, {llm.QUIRK_MAX_COMPLETION_TOKENS})
        await client.chat([{"role": "user", "content": "!say again"}], max_tokens=7)
        self.assertEqual((len(self.records), self.bodies()[2].get("max_completion_tokens")), (3, 7))
        # the next client for the same provider + model starts with what was learnt
        other = LLMClient(openai_provider(self.base, extra_body={"max_tokens": 99}), quirks=quirks)
        await other.chat([{"role": "user", "content": "!say x"}])
        self.assertEqual((len(self.records), self.bodies()[3].get("max_completion_tokens"), "max_tokens" in self.bodies()[3]),
                         (4, 99, False))

    async def test_ordinary_servers_keep_max_tokens(self):
        await self.start()
        client = LLMClient(openai_provider(self.base, temperature=0.2), backoff_base=0.01)
        await client.chat([{"role": "user", "content": "!say hi"}])
        self.assertEqual(len(self.records), 1)
        self.assertEqual((self.bodies()[0]["max_tokens"], self.bodies()[0]["temperature"]), (4096, 0.2))
        self.assertNotIn("max_completion_tokens", self.bodies()[0])
        self.assertEqual(client.quirks, set())

    async def test_temperature_and_max_tokens_both_rejected(self):
        await self.start(reject_max_tokens=True, reject_temperature=True)
        client = LLMClient(openai_provider(self.base, temperature=0.2), backoff_base=0.01, max_tries=1)
        self.assertEqual((await client.chat([{"role": "user", "content": "!say hi"}])).content, "hi")
        self.assertEqual(len(self.records), 3)           # two free repeats even with max_tries=1
        self.assertEqual(sorted(k for k in self.bodies()[2] if k in ("max_tokens", "max_completion_tokens", "temperature")),
                         ["max_completion_tokens"])
        self.assertEqual(client.quirks, {llm.QUIRK_MAX_COMPLETION_TOKENS, llm.QUIRK_NO_TEMPERATURE})


class OpenAIQuirkStubTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stub = await S.StubLLM().start()
        self.addAsyncCleanup(self.stub.close)

    def client(self, **over):
        return LLMClient(openai_provider(self.stub.base_url, **over), backoff_base=0.01)

    async def test_other_400s_that_name_the_fields_change_nothing(self):
        for error in ("max_tokens is too large: 4096. This model supports at most 2048 completion tokens.",
                      "This model's maximum context length is 8192 tokens, you requested 9000 (max_tokens=4096).",
                      "temperature must be between 0 and 2"):
            self.stub.script.append({"status": 400, "error": error})
            client = self.client(temperature=0.5)
            with self.assertRaises(LLMError):
                await client.chat([{"role": "user", "content": "go"}])
            self.assertEqual(client.quirks, set(), error)
        self.assertEqual(len(self.stub.requests), 3)

    def test_only_the_servers_own_words_teach(self):
        echo = "set max_tokens=100 and temperature=0 in config.py: both are unsupported, use something else instead"
        pydantic = json.dumps({"detail": [{"type": "extra_forbidden", "loc": ["body", "messages", 3, "reasoning_content"],
                                           "msg": "Extra inputs are not permitted", "input": echo, "url": "https://errors.pydantic.dev/x"}]})
        openai_range = json.dumps({"error": {
            "message": "Invalid 'max_tokens': integer above maximum value. Expected a value <= 4096, but got 8192 instead.",
            "type": "invalid_request_error", "param": "max_tokens", "code": "integer_above_max_value"}})
        other_param = json.dumps({"error": {"message": "Unsupported value: messages mention max_tokens and temperature.",
                                            "type": "invalid_request_error", "param": "messages[2].content", "code": "x"}})
        two_sentences = "The request is not supported by this deployment. You sent max_tokens=8192 and temperature=0.3."
        body = {"max_tokens": 8192, "temperature": 0.3}
        for status in (400, 422):
            for raw in (pydantic, openai_range, other_param, two_sentences, pydantic[:120]):
                client = LLMClient(openai_provider("http://x/v1", temperature=0.3, max_output_tokens=8192))
                flipped: set[str] = set()
                exc = LLMError("HTTP %d" % status, status=status, body=raw)
                self.assertFalse(client._learn(exc, body, flipped), (status, raw))
                self.assertEqual((client.quirks, flipped), (set(), set()), (status, raw))
        said, param = llm.server_said(pydantic)
        self.assertEqual((said, param), ("body.messages.3.reasoning_content: extra inputs are not permitted. extra_forbidden.", ""))
        self.assertEqual(llm.server_said(openai_range)[1], "max_tokens")
        # the same shapes about the field itself do teach
        learnt = []
        for raw in (json.dumps({"detail": [{"type": "extra_forbidden", "loc": ["body", "temperature"],
                                            "msg": "Extra inputs are not permitted", "input": 0.3}]}),
                    json.dumps({"error": {"message": "Unsupported value: 'temperature' does not support 0.3 with this model. "
                                                     "Only the default (1) value is supported.",
                                          "param": "temperature", "code": "unsupported_value"}}),
                    "temperature is deprecated for this model"):
            client = LLMClient(openai_provider("http://x/v1", temperature=0.3))
            learnt.append(client._learn(LLMError("x", status=400, body=raw), body, set()) and client.quirks)
        self.assertEqual(learnt, [{llm.QUIRK_NO_TEMPERATURE}] * 3)
        for raw in (json.dumps({"detail": [{"type": "extra_forbidden", "loc": ["body", "max_tokens"],
                                            "msg": "Extra inputs are not permitted", "input": 8192}]}),
                    "max_tokens is not compatible with this model, use max_completion_tokens"):
            client = LLMClient(openai_provider("http://x/v1"))
            self.assertTrue(client._learn(LLMError("x", status=400, body=raw), body, set()), raw)
            self.assertEqual(client.quirks, {llm.QUIRK_MAX_COMPLETION_TOKENS})

    async def test_echoed_request_text_and_range_errors_cost_no_retry(self):
        echo = {"detail": [{"type": "extra_forbidden", "loc": ["body", "messages", 1, "reasoning_content"],
                            "msg": "Extra inputs are not permitted",
                            "input": "set max_tokens=100 and temperature=0 in config.py " * 200}]}     # > 4000 chars
        ranged = {"error": {"message": "Invalid 'max_tokens': integer above maximum value. Expected a value <= 4096, "
                                       "but got 8192 instead.", "param": "max_tokens", "code": "integer_above_max_value"}}
        app = web.Application()
        seen: list[dict] = []
        replies = [echo, ranged]

        async def chat(request):
            seen.append(await request.json())
            return web.json_response(replies[len(seen) - 1], status=400)
        app.router.add_post("/v1/chat/completions", chat)
        base = await serve(self, app) + "/v1"
        for _ in replies:
            quirks: set[str] = set()
            client = LLMClient(openai_provider(base, temperature=0.3, max_output_tokens=8192), backoff_base=0.01, quirks=quirks)
            with self.assertRaises(LLMError) as caught:
                await client.chat([{"role": "user", "content": "go"}])
            self.assertEqual((caught.exception.status, quirks), (400, set()))
        self.assertEqual(len(seen), 2)                              # one request each: no free repeat
        self.assertTrue(all(b["max_tokens"] == 8192 and b["temperature"] == 0.3 for b in seen))

    async def test_server_that_only_knows_max_tokens_gets_it_back(self):
        self.stub.script += [{"status": 400, "error": "Unrecognized request argument supplied: max_completion_tokens"},
                             {"content": "ok"}]
        client = self.client()
        client.quirks.add(llm.QUIRK_MAX_COMPLETION_TOKENS)      # learnt from another model on this row
        self.assertEqual((await client.chat([{"role": "user", "content": "go"}])).content, "ok")
        self.assertIn("max_completion_tokens", self.stub.requests[0])
        self.assertEqual(self.stub.requests[1]["max_tokens"], 4096)
        self.assertNotIn("max_completion_tokens", self.stub.requests[1])
        self.assertEqual(client.quirks, set())

    async def test_contradicting_errors_do_not_loop(self):
        self.stub.script += [
            {"status": 400, "error": "Unsupported parameter: 'max_tokens'. Use 'max_completion_tokens' instead."},
            {"status": 400, "error": "Unsupported parameter: 'max_completion_tokens'."},
            {"content": "must not be reached"}]
        with self.assertRaises(LLMError):
            await self.client().chat([{"role": "user", "content": "go"}])
        self.assertEqual(len(self.stub.requests), 2)

    async def test_runtime_remembers_per_model_and_forgets_on_edit(self):
        def reply(body):
            if "max_tokens" in body:
                return {"status": 400, "error": "Unsupported parameter: 'max_tokens' is not supported with this "
                                                "model. Use 'max_completion_tokens' instead."}
            if not any(m["role"] == "tool" for m in body["messages"]):
                return {"tool_calls": [S.tool_call("shell_exec", {"command": "ls"}, "c1")]}
            return {"content": "done"}
        self.stub.script += [reply] * 3
        ctx = S.make_ctx()
        pid = S.add_provider(ctx.db, self.stub.base_url)
        program = S.add_program(ctx.db)
        rt = Runtime(ctx)
        rt.llm_backoff = 0.01
        ctx.runtime = rt
        await rt.start()
        self.addAsyncCleanup(rt.close)
        await rt.submit(program, "go")

        def quiet():
            state = rt._states.get(program)
            return state is not None and state.run_id is None and not state.queue and (
                state.worker is None or state.worker.done())
        await S.wait_until(quiet, 10)
        self.assertEqual(["max_tokens" in b for b in self.stub.requests], [True, False, False])
        self.assertEqual(self.stub.requests[2]["max_completion_tokens"], 4096)
        self.assertEqual(list(rt._quirks.values()), [{llm.QUIRK_MAX_COMPLETION_TOKENS}])
        self.assertEqual(next(iter(rt._quirks))[0], pid)
        rt.forget_provider(pid)
        self.assertEqual(rt._quirks, {})


# ---------------------------------------------------------------------------------------------
# storage and API
# ---------------------------------------------------------------------------------------------

class MigrationTests(unittest.TestCase):
    def test_existing_providers_become_openai_and_reopening_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cybertron.db")
            old = sqlite3.connect(path)
            old.executescript(
                "CREATE TABLE providers(id INTEGER PRIMARY KEY, name TEXT, base_url TEXT, api_key TEXT, model TEXT, "
                "headers TEXT, verify_tls INTEGER, vision INTEGER, context_tokens INTEGER, max_output_tokens INTEGER, "
                "temperature REAL, extra_body TEXT, is_default INTEGER);"
                "INSERT INTO providers(name, base_url, model, is_default) VALUES('DeepSeek', 'https://api.deepseek.com/v1', 'deepseek-chat', 1);")
            old.commit()
            old.close()
            db = Database(path)
            self.assertEqual(db.q("SELECT name, protocol FROM providers"), [{"name": "DeepSeek", "protocol": "openai"}])
            db.x("INSERT INTO providers(name, base_url, model, protocol) VALUES('Claude', 'https://api.anthropic.com', 'm', 'anthropic')")
            db.x("INSERT INTO providers(name, base_url, model) VALUES('Local', 'http://x/v1', 'm')")
            db.x("UPDATE providers SET protocol='' WHERE name='Local'")
            db.close()
            db = Database(path)                 # second start: nothing to add, values kept
            self.assertEqual([r["protocol"] for r in db.q("SELECT protocol FROM providers ORDER BY id")],
                             ["openai", "anthropic", "openai"])
            self.assertEqual(ProviderConfig.from_row(db.one("SELECT * FROM providers WHERE name='Claude'")).protocol,
                             "anthropic")
            db.close()
        fresh = Database(":memory:")
        fresh.x("INSERT INTO providers(name) VALUES('new')")
        self.assertEqual(fresh.one("SELECT protocol FROM providers")["protocol"], "openai")
        fresh.close()


try:
    from test_foundation_support import Harness
    HAVE_API = True
except Exception:                               # pragma: no cover - foundation not importable
    HAVE_API = False


@unittest.skipUnless(HAVE_API, "control server not importable")
class ProviderApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await Harness.start(login=True)
        self.call = self.h.call

    async def asyncTearDown(self):
        await self.h.close()

    async def test_protocol_field(self):
        plain = await self.h.make_provider()
        self.assertEqual(plain["protocol"], "openai")
        claude = (await self.call("POST", "/api/providers", {
            "name": "Claude", "protocol": "anthropic", "model": "claude-opus-5-5", "api_key": "sk-ant-x"},
            expect=201))["provider"]
        self.assertEqual((claude["protocol"], claude["base_url"]), ("anthropic", "https://api.anthropic.com"))
        custom = (await self.call("POST", "/api/providers", {
            "name": "Gateway", "protocol": "anthropic", "base_url": "http://gw.local:4000/v1/", "model": "m"},
            expect=201))["provider"]
        self.assertEqual(custom["base_url"], "http://gw.local:4000/v1")
        listing = await self.call("GET", "/api/providers")
        self.assertEqual([p["protocol"] for p in listing["providers"]], ["openai", "anthropic", "anthropic"])
        state = await self.call("GET", "/api/state")
        self.assertEqual([p["protocol"] for p in state["providers"]], ["openai", "anthropic", "anthropic"])

        out = await self.call("PUT", f"/api/providers/{plain['id']}", {"protocol": "anthropic"})
        self.assertEqual((out["protocol"], out["provider"]["protocol"], out["base_url"]),
                         ("anthropic", "anthropic", "https://api.deepseek.com/v1"))
        out = await self.call("PUT", f"/api/providers/{plain['id']}", {"name": "Renamed"})
        self.assertEqual(out["protocol"], "anthropic")            # untouched by other edits
        out = await self.call("PUT", f"/api/providers/{plain['id']}", {"protocol": "openai"})
        self.assertEqual(out["protocol"], "openai")

    async def test_protocol_validation(self):
        base = {"name": "P", "base_url": "https://x.example/v1", "model": "m"}
        for bad in ("claude", "OpenAI", "", None, 1, ["anthropic"]):
            await self.call("POST", "/api/providers", {**base, "protocol": bad}, expect=400)
        await self.call("POST", "/api/providers", {"name": "P", "model": "m"}, expect=400)              # openai needs a URL
        await self.call("POST", "/api/providers", {"name": "P", "model": "m", "protocol": "openai"}, expect=400)
        await self.call("POST", "/api/providers", {"name": "P", "model": "m", "protocol": "anthropic",
                                                   "base_url": "ftp://x"}, expect=400)
        self.assertEqual((await self.call("GET", "/api/providers"))["providers"], [])
        p = await self.h.make_provider()
        await self.call("PUT", f"/api/providers/{p['id']}", {"protocol": "gemini"}, expect=400)
        self.assertEqual((await self.call("GET", "/api/providers"))["providers"][0]["protocol"], "openai")


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------------------------
# the whole server: provider created over HTTP, real runtime, real database
# ---------------------------------------------------------------------------------------------

try:
    import aiohttp
    from aiohttp.test_utils import TestClient, TestServer
    from cybertron.app import create_app
    HAVE_APP = True
except Exception:                               # pragma: no cover
    HAVE_APP = False


@unittest.skipUnless(HAVE_APP, "control server not importable")
class AnthropicServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import shutil
        from pathlib import Path
        self.mock = mock_llm.create_app("sk-ant-test")
        self.root = await serve(self, self.mock)
        self.records = self.mock[mock_llm.K_REQUESTS]
        tmp = Path(tempfile.mkdtemp(prefix="ct-anthropic-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "web").mkdir()
        (tmp / "web" / "index.html").write_text("<!doctype html><title>APP</title>", encoding="utf-8")
        self.app = create_app(data_dir=tmp / "data", web_dir=tmp / "web", novnc_dir=tmp / "novnc", fake=True,
                              auth_mode="none")
        self.app["ctx"].runtime.llm_backoff = 0.01
        self.client = TestClient(TestServer(self.app), cookie_jar=aiohttp.CookieJar(unsafe=True))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def call(self, method, path, body=None, expect=200):
        resp = await self.client.request(method, path, headers={"X-Cybertron": "1"},
                                         **({"json": body} if body is not None else {}))
        text = await resp.text()
        self.assertEqual(resp.status, expect, "%s %s -> %s" % (method, path, text[:400]))
        return json.loads(text)

    async def test_provider_test_models_and_a_run(self):
        p = (await self.call("POST", "/api/providers", {
            "name": "Claude", "protocol": "anthropic", "base_url": self.root + "/v1", "model": "mock-1",
            "api_key": "sk-ant-test", "vision": True, "temperature": 0.3}, expect=201))["provider"]
        self.assertEqual(p["protocol"], "anthropic")
        out = await self.call("POST", "/api/providers/%d/test" % p["id"])
        self.assertEqual((out["ok"], out["tools_ok"]), (True, True))
        self.assertEqual(await self.call("GET", "/api/providers/%d/models" % p["id"]), {"models": ["mock-1"]})
        program = (await self.call("POST", "/api/programs", {"name": "Scout", "role": "Tester", "provider_id": p["id"]},
                               expect=201))["program"]
        url = "/api/programs/%d" % program["id"]
        await self.call("POST", url + "/messages", {
            "text": '!think Checking.\n!tool shell_exec {"command": "echo hi"}\n!say It printed hi.'})
        rt = self.app["ctx"].runtime

        def quiet():
            state = rt._states.get(program["id"])
            return state is not None and state.run_id is None and not state.queue
        await S.wait_until(quiet, 15)
        messages = (await self.call("GET", url + "/messages"))["messages"]
        self.assertEqual(messages[-1]["content"], "It printed hi.")
        self.assertIn("Checking.", [m["reasoning"] for m in messages])
        self.assertEqual([m["tool"]["status"] for m in messages if m["tool"]], ["ok"])
        chats = [r for r in self.records if r["path"] == "/v1/messages"]
        self.assertEqual(len(chats), 4)                         # 2 for TEST, 2 for the run
        self.assertTrue(all(r["x_api_key"] == "sk-ant-test" and "temperature" not in r["body"] for r in chats))
        self.assertIn("You are **Scout**", chats[-1]["body"]["system"][0]["text"])
        # switching the protocol back sends the same program to chat/completions
        await self.call("PUT", "/api/providers/%d" % p["id"], {"protocol": "openai"})
        await self.call("POST", url + "/messages", {"text": "!say back on chat completions"})
        await S.wait_until(lambda: self.records[-1]["path"] == "/v1/chat/completions", 15)
        await S.wait_until(quiet, 15)
        messages = (await self.call("GET", url + "/messages"))["messages"]
        self.assertEqual(messages[-1]["content"], "back on chat completions")
        self.assertEqual(self.records[-1]["authorization"], "Bearer sk-ant-test")
