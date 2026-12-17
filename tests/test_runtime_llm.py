"""llm.py: SSE decoding, tool-call assembly, think stripping, retries, fallbacks, provider test."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import test_runtime_support as S  # noqa: E402

from cybertron import llm  # noqa: E402
from cybertron.llm import LLMClient, LLMError, SSEParser, ThinkSplitter, ToolCallAssembler  # noqa: E402


def provider(base_url, **over):
    row = {"id": 1, "name": "stub", "base_url": base_url, "api_key": "sk-test", "model": "stub-model",
           "headers": "{}", "verify_tls": 1, "vision": 0, "context_tokens": 64000, "max_output_tokens": 4096,
           "temperature": None, "extra_body": "{}"}
    row.update(over)
    return row


class SSEParserTests(unittest.TestCase):
    def test_comments_crlf_and_done(self):
        p = SSEParser()
        out = p.feed(b": keep-alive\r\n\r\ndata: {\"a\": 1}\r\n\r\nevent: x\nid: 3\ndata: [DONE]\n\n")
        self.assertEqual(out, ['{"a": 1}', "[DONE]"])

    def test_bytes_split_anywhere(self):
        stream = b'data: {"text": "h\xc3\xa9llo"}\n\ndata: {"n": 2}\n\ndata: [DONE]\n\n'
        for size in (1, 2, 3, 5, 7, 11):
            p = SSEParser()
            out = []
            for i in range(0, len(stream), size):
                out += p.feed(stream[i:i + size])
            out += p.flush()
            self.assertEqual([json.loads(x) if x != "[DONE]" else x for x in out],
                             [{"text": "héllo"}, {"n": 2}, "[DONE]"], "slice size %d" % size)

    def test_multiline_data_and_missing_blank_lines(self):
        p = SSEParser()
        self.assertEqual(p.feed(b'data: {"a":\ndata: 1}\n\n'), ['{"a":\n1}'])
        # Servers that forget the blank separator still produce one event per data line.
        self.assertEqual(p.feed(b'data: {"b": 1}\ndata: {"c": 2}\n'), ['{"b": 1}', '{"c": 2}'])

    def test_flush_emits_unterminated_tail(self):
        p = SSEParser()
        self.assertEqual(p.feed(b'data: {"a": 1}'), [])
        self.assertEqual(p.flush(), ['{"a": 1}'])


class ThinkTests(unittest.TestCase):
    def run_split(self, chunks):
        splitter = ThinkSplitter()
        content, reasoning = "", ""
        for chunk in chunks:
            for kind, text in splitter.feed(chunk):
                if kind == "content":
                    content += text
                else:
                    reasoning += text
        for kind, text in splitter.flush():
            if kind == "content":
                content += text
            else:
                reasoning += text
        return content, reasoning

    def test_tags_split_across_chunks(self):
        text = "<think>step one\nstep two</think>\n\nThe answer is 4."
        for size in (1, 2, 3, 4, 9, 100):
            chunks = [text[i:i + size] for i in range(0, len(text), size)]
            self.assertEqual(self.run_split(chunks), ("The answer is 4.", "step one\nstep two"), size)

    def test_no_think_passthrough_and_lookalikes(self):
        self.assertEqual(self.run_split(["Hello ", "<b>world</b>"]), ("Hello <b>world</b>", ""))
        self.assertEqual(self.run_split(["<", "thing> x"]), ("<thing> x", ""))
        # A think tag that is not at the start is ordinary text.
        self.assertEqual(self.run_split(["Use <think>…</think> tags"]), ("Use <think>…</think> tags", ""))

    def test_unclosed_think_is_all_reasoning(self):
        self.assertEqual(self.run_split(["<think>never ", "closes"]), ("", "never closes"))

    def test_split_think_closing_tag_only(self):
        self.assertEqual(llm.split_think("pondering\n</think>\nResult"), ("Result", "pondering"))
        self.assertEqual(llm.split_think("<think>a</think>b"), ("b", "a"))
        self.assertEqual(llm.split_think("plain"), ("plain", ""))


class AssemblerTests(unittest.TestCase):
    def test_many_chunks_by_index(self):
        a = ToolCallAssembler()
        a.feed([{"index": 0, "id": "c1", "function": {"name": "shell_exec", "arguments": ""}}])
        a.feed([{"index": 1, "id": "c2", "function": {"name": "file_read", "arguments": '{"pa'}}])
        a.feed([{"index": 0, "function": {"arguments": '{"command":'}}])
        a.feed([{"index": 0, "function": {"arguments": '"ls"}'}}, {"index": 1, "function": {"arguments": 'th":"/x"}'}}])
        self.assertEqual(a.result(), [
            {"id": "c1", "name": "shell_exec", "arguments": '{"command":"ls"}'},
            {"id": "c2", "name": "file_read", "arguments": '{"path":"/x"}'}])

    def test_single_chunk_dict_arguments_and_missing_id(self):
        a = ToolCallAssembler()
        a.feed([{"index": 0, "function": {"name": "ping", "arguments": {"value": "ok"}}}])
        (call,) = a.result()
        self.assertEqual((call["name"], json.loads(call["arguments"])), ("ping", {"value": "ok"}))
        self.assertTrue(call["id"].startswith("call_"))

    def test_no_index_and_reused_index(self):
        a = ToolCallAssembler()
        a.feed([{"id": "a", "function": {"name": "one", "arguments": "{"}}])
        a.feed([{"function": {"arguments": "}"}}])
        a.feed([{"id": "b", "function": {"name": "two", "arguments": "{}"}}])
        self.assertEqual([(c["id"], c["name"], c["arguments"]) for c in a.result()],
                         [("a", "one", "{}"), ("b", "two", "{}")])
        b = ToolCallAssembler()     # complete calls that all claim index 0
        b.feed([{"index": 0, "id": "x", "function": {"name": "one", "arguments": "{}"}}])
        b.feed([{"index": 0, "id": "y", "function": {"name": "two", "arguments": "{}"}}])
        self.assertEqual([c["name"] for c in b.result()], ["one", "two"])

    def test_empty_arguments_become_empty_object(self):
        a = ToolCallAssembler()
        a.feed([{"index": 0, "id": "c", "function": {"name": "browser_snapshot"}}])
        self.assertEqual(a.result()[0]["arguments"], "{}")


class BodyTests(unittest.TestCase):
    def test_extra_body_merge_and_protection(self):
        client = LLMClient(provider("http://x/v1/", temperature=0.2,
                                    extra_body={"thinking": {"type": "enabled"}, "top_p": 0.9, "messages": [],
                                                "stream_options": {"extra": 1}}))
        body = client.build_body([{"role": "user", "content": "hi"}], [{"type": "function"}], None, True)
        self.assertEqual(body["messages"], [{"role": "user", "content": "hi"}])
        self.assertEqual(body["thinking"], {"type": "enabled"})
        self.assertEqual(body["stream_options"], {"include_usage": True, "extra": 1})
        self.assertEqual((body["top_p"], body["temperature"], body["max_tokens"], body["model"]),
                         (0.9, 0.2, 4096, "stub-model"))
        self.assertEqual(client.cfg.base_url, "http://x/v1")
        plain = client.build_body([], None, "other", False)
        self.assertNotIn("stream_options", plain)
        self.assertNotIn("tools", plain)
        self.assertEqual(plain["model"], "other")


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.stub = await S.StubLLM().start()
        self.addAsyncCleanup(self.stub.close)

    def client(self, **over):
        kwargs = {"backoff_base": 0.01}
        kwargs.update(over.pop("client", {}))
        return LLMClient(provider(self.stub.base_url, **over), **kwargs)

    async def test_stream_content_reasoning_tools_sliced(self):
        calls = [S.tool_call("shell_exec", {"command": "echo héllo && ls -la /tmp"}, "c1"),
                 S.tool_call("file_read", {"path": "/etc/hosts"}, "c2")]
        self.stub.script.append({"reasoning": "Let me think about it.", "content": "Working on it…",
                                 "tool_calls": calls, "slice": 5})
        deltas = []
        result = await self.client().chat([{"role": "user", "content": "go"}], tools=[{"type": "function"}],
                                          on_delta=lambda kind, text: deltas.append((kind, text)))
        self.assertEqual(result.content, "Working on it…")
        self.assertEqual(result.reasoning, "Let me think about it.")
        self.assertTrue(result.reasoning_native)
        self.assertEqual([(c["id"], c["name"], json.loads(c["arguments"])) for c in result.tool_calls],
                         [("c1", "shell_exec", {"command": "echo héllo && ls -la /tmp"}),
                          ("c2", "file_read", {"path": "/etc/hosts"})])
        self.assertEqual(result.finish_reason, "tool_calls")
        self.assertEqual(result.usage, {"prompt_tokens": 11, "completion_tokens": 7})
        self.assertEqual("".join(t for k, t in deltas if k == "content"), "Working on it…")
        self.assertEqual("".join(t for k, t in deltas if k == "reasoning"), "Let me think about it.")
        self.assertLess(max(i for i, d in enumerate(deltas) if d[0] == "reasoning"),
                        min(i for i, d in enumerate(deltas) if d[0] == "content"))
        body, headers = self.stub.requests[0], self.stub.headers[0]
        self.assertTrue(body["stream"])
        self.assertEqual(body["stream_options"], {"include_usage": True})
        self.assertEqual(headers["Authorization"], "Bearer sk-test")

    async def test_args_in_one_chunk_no_usage_no_done(self):
        self.stub.script.append({"tool_calls": [S.tool_call("ping", {"value": "ok"})], "args_one_chunk": True,
                                 "no_usage": True, "no_done": True})
        result = await self.client().chat([{"role": "user", "content": "go"}])
        self.assertEqual(result.tool_calls[0]["arguments"], '{"value": "ok"}')
        self.assertEqual(result.usage, {})
        self.assertEqual(result.content, "")

    async def test_reasoning_alias_and_inline_think(self):
        self.stub.script.append({"reasoning": "alias field", "reasoning_key": "reasoning", "content": "A"})
        result = await self.client().chat([{"role": "user", "content": "go"}])
        self.assertEqual((result.reasoning, result.content, result.reasoning_native), ("alias field", "A", True))
        self.stub.script.append({"content": "<think>inline thoughts</think>\n\nFinal.", "piece": 3})
        deltas = []
        result = await self.client().chat([{"role": "user", "content": "go"}],
                                          on_delta=lambda k, t: deltas.append((k, t)))
        self.assertEqual((result.content, result.reasoning), ("Final.", "inline thoughts"))
        self.assertFalse(result.reasoning_native)
        self.assertNotIn("think>", "".join(t for _, t in deltas))

    async def test_non_streaming_json_fallback(self):
        self.stub.script.append({"mode": "json", "content": "plain json", "reasoning": "r",
                                 "tool_calls": [S.tool_call("ping", {"value": "ok"})]})
        deltas = []
        result = await self.client().chat([{"role": "user", "content": "go"}], on_delta=lambda k, t: deltas.append(k))
        self.assertEqual((result.content, result.reasoning), ("plain json", "r"))
        self.assertEqual(result.tool_calls[0]["name"], "ping")
        self.assertEqual(result.usage["prompt_tokens"], 11)
        self.assertEqual(deltas, ["reasoning", "content"])

    async def test_sse_body_with_wrong_content_type(self):
        self.stub.script.append({"content": "mislabelled", "content_type": "application/json"})
        result = await self.client().chat([{"role": "user", "content": "go"}])
        self.assertEqual(result.content, "mislabelled")

    async def test_retries_on_5xx_and_429_then_succeeds(self):
        self.stub.script += [{"status": 500}, {"status": 429, "headers": {"Retry-After": "0"}}, {"content": "third"}]
        result = await self.client().chat([{"role": "user", "content": "go"}])
        self.assertEqual(result.content, "third")
        self.assertEqual(len(self.stub.requests), 3)

    async def test_gives_up_after_three_tries(self):
        self.stub.script += [{"status": 503, "error": "overloaded"}] * 4
        with self.assertRaises(LLMError) as caught:
            await self.client().chat([{"role": "user", "content": "go"}])
        self.assertEqual(caught.exception.status, 503)
        self.assertIn("overloaded", str(caught.exception))
        self.assertEqual(len(self.stub.requests), 3)

    async def test_client_errors_are_not_retried(self):
        self.stub.script.append({"status": 401, "error": "bad key"})
        with self.assertRaises(LLMError) as caught:
            await self.client().chat([{"role": "user", "content": "go"}])
        self.assertIn("API key", str(caught.exception))
        self.assertEqual(len(self.stub.requests), 1)

    async def test_connection_refused_is_retried_then_reported(self):
        client = LLMClient(provider("http://127.0.0.1:9/v1"), backoff_base=0.01)
        with self.assertRaises(LLMError) as caught:
            await client.chat([{"role": "user", "content": "go"}])
        self.assertTrue(caught.exception.retryable)
        self.assertIn("Cannot reach", str(caught.exception))

    async def test_stream_options_rejected_falls_back(self):
        self.stub.script += [{"status": 400, "error": "Unknown parameter: stream_options"}, {"content": "ok"}]
        client = self.client()
        result = await client.chat([{"role": "user", "content": "go"}])
        self.assertEqual(result.content, "ok")
        self.assertNotIn("stream_options", self.stub.requests[1])
        await client.chat([{"role": "user", "content": "again"}])
        self.assertNotIn("stream_options", self.stub.requests[2])

    async def test_error_inside_stream(self):
        self.stub.script.append({"raw": b'data: {"error": {"message": "context length exceeded"}}\n\n'})
        with self.assertRaises(LLMError) as caught:
            await self.client().chat([{"role": "user", "content": "go"}])
        self.assertIn("context length exceeded", str(caught.exception))

    async def test_no_auth_header_without_key_and_custom_headers(self):
        client = self.client(api_key="", headers={"X-Tenant": "grid"}, extra_body={"thinking": {"type": "disabled"}})
        await client.chat([{"role": "user", "content": "go"}])
        self.assertNotIn("Authorization", self.stub.headers[0])
        self.assertEqual(self.stub.headers[0]["X-Tenant"], "grid")
        self.assertEqual(self.stub.requests[0]["thinking"], {"type": "disabled"})

    async def test_idle_timeout_between_chunks(self):
        self.stub.script.append({"content": "never finishes", "stall": 5})
        client = self.client(client={"idle_timeout": 0.2, "max_tries": 1})
        started = asyncio.get_running_loop().time()
        with self.assertRaises(LLMError) as caught:
            await client.chat([{"role": "user", "content": "go"}])
        self.assertLess(asyncio.get_running_loop().time() - started, 3)
        self.assertIn("Timed out", str(caught.exception))

    async def test_no_retry_after_text_was_streamed(self):
        self.stub.script.append({"content": "partial text then silence", "stall": 5})
        deltas = []
        client = self.client(client={"idle_timeout": 0.2})
        with self.assertRaises(LLMError):
            await client.chat([{"role": "user", "content": "go"}], on_delta=lambda k, t: deltas.append(t))
        self.assertTrue(deltas)
        self.assertEqual(len(self.stub.requests), 1)

    async def test_cancel_mid_stream(self):
        hold = asyncio.Event()
        self.stub.script.append({"content": "blocked", "hold": hold})
        task = asyncio.ensure_future(self.client().chat([{"role": "user", "content": "go"}]))
        await S.wait_until(lambda: self.stub.requests)
        await asyncio.sleep(0.05)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        hold.set()

    async def test_provider_test_ok_with_tools(self):
        self.stub.script += [{"content": "pong"}, {"tool_calls": [S.tool_call("ping", {"value": "ok"})]}]
        out = await llm.test_provider(provider(self.stub.base_url), backoff_base=0.01)
        self.assertEqual((out["ok"], out["detail"], out["tools_ok"]), (True, "pong", True))
        self.assertIsInstance(out["latency_ms"], int)
        self.assertEqual(self.stub.requests[1]["tools"][0]["function"]["name"], "ping")

    async def test_provider_test_without_tool_support_and_failure(self):
        self.stub.script += [{"content": "pong"}, {"content": "I cannot call tools"}]
        out = await llm.test_provider(provider(self.stub.base_url), backoff_base=0.01)
        self.assertEqual((out["ok"], out["tools_ok"]), (True, False))
        self.assertIn("tool", out["detail"])
        self.stub.script += [{"status": 401, "error": "invalid api key"}]
        out = await llm.test_provider(provider(self.stub.base_url), backoff_base=0.01)
        self.assertEqual((out["ok"], out["tools_ok"]), (False, False))
        self.assertIn("invalid api key", out["detail"])

    async def test_list_models(self):
        self.assertEqual(await llm.list_models(provider(self.stub.base_url)), ["alpha", "stub-model"])
        self.assertEqual(await llm.list_models(provider("http://127.0.0.1:9/v1")), [])


if __name__ == "__main__":
    unittest.main()
