"""Tests for scripts/mock_llm.py: script parsing, turn selection and the HTTP wire format."""
from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import mock_llm as m

REPO_ROOT = Path(__file__).resolve().parent.parent


# ----------------------------------------------------------------------------- helpers

def http(method, url, body=None, headers=None, timeout=20):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def chat(base, messages, stream=True, **extra):
    body = {"model": "mock-1", "messages": messages, "stream": stream}
    if stream:
        body["stream_options"] = {"include_usage": True}
    body.update(extra)
    return http("POST", base + "/chat/completions", body)


def sse_events(raw):
    """Parse an SSE body into the list of decoded ``data:`` payloads ('[DONE]' kept as str)."""
    out = []
    for block in raw.decode("utf-8").split("\n\n"):
        lines = [ln[5:].lstrip() for ln in block.split("\n") if ln.startswith("data:")]
        if not lines:
            continue
        data = "\n".join(lines)
        out.append(data if data == "[DONE]" else json.loads(data))
    return out


def assemble(events):
    """Fold streamed chunks into ``{"content","reasoning","tool_calls","finish","usage"}``."""
    result = {"content": "", "reasoning": "", "tool_calls": {}, "finish": None, "usage": None,
              "content_chunks": 0, "arg_chunks": 0}
    for ev in events:
        if ev == "[DONE]":
            continue
        if ev.get("usage"):
            result["usage"] = ev["usage"]
        for choice in ev.get("choices", []):
            delta = choice.get("delta") or {}
            if delta.get("content"):
                result["content"] += delta["content"]
                result["content_chunks"] += 1
            if delta.get("reasoning_content"):
                result["reasoning"] += delta["reasoning_content"]
            for tc in delta.get("tool_calls") or []:
                slot = result["tool_calls"].setdefault(
                    tc["index"], {"id": None, "name": None, "arguments": ""})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["name"] = fn["name"]
                if fn.get("arguments"):
                    slot["arguments"] += fn["arguments"]
                    result["arg_chunks"] += 1
            if choice.get("finish_reason"):
                result["finish"] = choice["finish_reason"]
    result["tool_calls"] = [result["tool_calls"][i] for i in sorted(result["tool_calls"])]
    return result


def stream_chat(base, messages, **extra):
    status, headers, raw = chat(base, messages, stream=True, **extra)
    assert status == 200, raw
    assert headers.get("Content-Type", "").startswith("text/event-stream")
    events = sse_events(raw)
    assert events[-1] == "[DONE]"
    return assemble(events)


def user(text):
    return {"role": "user", "content": text}


def follow(messages, reply, results):
    """Append the assistant tool-call turn in ``reply`` plus one tool result per call."""
    calls = [{"id": c["id"], "type": "function",
              "function": {"name": c["name"], "arguments": c["arguments"]}}
             for c in reply["tool_calls"]]
    out = list(messages) + [{"role": "assistant", "content": None, "tool_calls": calls}]
    for call, text in zip(calls, results):
        out.append({"role": "tool", "tool_call_id": call["id"], "content": text})
    return out


# ----------------------------------------------------------------------------- pure logic

def test_parse_script_collects_every_directive():
    s = m.parse_script(
        "!think plan it\n"
        "!slow 1.5\n"
        "!error 503 2\n"
        '!tool shell_exec {"command": "echo hi"}\n'
        "!tool desktop_screenshot\n"
        "!say all done\n"
        "!say second line\n"
        "some prose")
    assert s.has_directive and not s.problems
    assert s.think == "plan it"
    assert s.slow == 1.5
    assert (s.error_status, s.error_times) == (503, 2)
    assert [[t.name for t in step] for step in s.steps] == [["shell_exec"], ["desktop_screenshot"]]
    assert json.loads(s.steps[0][0].arguments) == {"command": "echo hi"}
    assert s.steps[1][0].arguments == "{}"
    assert s.say == "all done\nsecond line"
    assert s.plain == "some prose"


def test_parse_parallel_prefix_and_standalone_forms():
    prefixed = m.parse_script("!parallel !tool a {}\n!tool b {}\n!tool c {}")
    assert [[t.name for t in step] for step in prefixed.steps] == [["a", "b"], ["c"]]
    standalone = m.parse_script("!tool a\n!parallel\n!tool b\n!tool c")
    assert [[t.name for t in step] for step in standalone.steps] == [["a"], ["b", "c"]]
    lonely = m.parse_script("!parallel !tool a {}")
    assert lonely.problems


def test_parse_reports_bad_directives():
    assert m.parse_script("!tool shell_exec {not json}").problems
    assert m.parse_script("!tool shell_exec [1, 2]").problems
    assert m.parse_script("!tool").problems
    assert m.parse_script("!error teapot").problems
    assert m.parse_script("!error 200").problems
    assert m.parse_script("!slow fast").problems
    raw = m.parse_script("!toolraw shell_exec {not json}")
    assert not raw.problems and raw.steps[0][0].arguments == "{not json}"


def test_unknown_bang_word_is_plain_text():
    s = m.parse_script("!wow that worked")
    assert not s.has_directive and s.plain == "!wow that worked"


def test_split_text_always_yields_several_pieces():
    assert m.split_text("", 7) == []
    assert m.split_text("a", 7) == ["a"]
    assert m.split_text("hello", 7) == ["hel", "lo"]
    pieces = m.split_text("x" * 10000, 7)
    assert "".join(pieces) == "x" * 10000
    assert 2 <= len(pieces) <= m.MAX_PIECES


def test_decide_is_stateless_and_counts_turns_after_the_script_message():
    script = user('!tool file_write {"path": "a", "content": "1"}\n!tool file_read {"path": "a"}')
    old = [user("!tool shell_exec {}"),
           {"role": "assistant", "content": None, "tool_calls": [
               {"id": "x", "type": "function", "function": {"name": "shell_exec", "arguments": "{}"}}]},
           {"role": "tool", "tool_call_id": "x", "content": "old"},
           {"role": "assistant", "content": "Done."}]
    first = m.decide({"messages": old + [script]})
    assert [c["function"]["name"] for c in first.tool_calls] == ["file_write"]
    again = m.decide({"messages": old + [script]})
    assert [c["function"]["name"] for c in again.tool_calls] == ["file_write"]
    assert first.tool_calls[0]["id"] != again.tool_calls[0]["id"]


def test_decide_skips_image_messages_when_looking_for_the_script():
    messages = [
        {"role": "system", "content": "sys"},
        user("!tool desktop_screenshot {}\n!say seen it"),
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "desktop_screenshot", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "2 windows"},
        {"role": "user", "content": [
            {"type": "text", "text": "Screenshot from desktop_screenshot"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]},
    ]
    turn = m.decide({"messages": messages})
    assert not turn.tool_calls and turn.content == "seen it"


def test_decide_reads_text_parts_content():
    turn = m.decide({"messages": [
        {"role": "user", "content": [{"type": "text", "text": "!say from parts"}]}]})
    assert turn.content == "from parts"


def test_decide_takes_the_script_of_a_team_run_from_the_system_prompt():
    block = ('You are Nova.\n\n```mock-team\n!tool team_inbox {}\n!tool team_reply {"message_id": "$REQUEST", "text": "42"}\n'
             "!say all done\n```\n\nMore text.")
    notice = user("[Team inbox] 1 message is waiting from Atlas. Read it with team_inbox.")
    start = [{"role": "system", "content": block}, user("!say not this"), {"role": "assistant", "content": "not this"}, notice]
    first = m.decide({"messages": start})
    assert [c["function"]["name"] for c in first.tool_calls] == ["team_inbox"]

    def after(text):
        return [*start, {"role": "assistant", "content": None, "tool_calls": first.tool_calls},
                {"role": "tool", "tool_call_id": first.tool_calls[0]["id"], "content": text}]
    line = 'From another program.\n{"message_id": %d, "kind": "question", "answer_with": "team_reply", "text": "%s"}'
    second = m.decide({"messages": after(line % (7, 'x'))})
    assert json.loads(second.tool_calls[0]["function"]["arguments"]) == {"message_id": 7, "text": "42"}
    # A message that wants no answer, whatever its text says: there is nothing to reply to.
    third = m.decide({"messages": after('{"message_id": 8, "kind": "note", "text": "{\\"message_id\\": 9, \\"answer_with\\": 1}"}')})
    assert not third.tool_calls and third.content == "all done"
    # Without a block the notice is echoed, and the script of a user is never taken from the prompt.
    assert m.decide({"messages": [notice]}).content == notice["content"]
    assert m.decide({"messages": [start[0], user("hello")]}).content == "hello"


def test_decide_without_any_user_message():
    assert m.decide({"messages": [{"role": "system", "content": "s"}]}).content


# ----------------------------------------------------------------------------- HTTP: basics

def test_models_lists_mock_1(mock_llm):
    for url in (mock_llm + "/models", mock_llm.root + "/models"):
        status, _, raw = http("GET", url)
        assert status == 200
        assert [d["id"] for d in json.loads(raw)["data"]] == ["mock-1"]


def test_fixture_is_a_url_string_with_extras(mock_llm, mock_llm_url):
    assert isinstance(mock_llm, str) and mock_llm == mock_llm_url
    assert mock_llm == "http://127.0.0.1:%d/v1" % mock_llm.port
    assert mock_llm.url == mock_llm.base_url == mock_llm_url
    assert mock_llm.model == "mock-1"


def test_echo_stream_is_chunked_and_ends_with_usage(mock_llm):
    status, _, raw = chat(mock_llm, [{"role": "system", "content": "s"},
                                     user("hello there, grid")])
    assert status == 200
    events = sse_events(raw)
    assert events[-1] == "[DONE]"
    assert events[0]["choices"][0]["delta"]["role"] == "assistant"
    assert events[0]["object"] == "chat.completion.chunk"
    usage_chunk = events[-2]
    assert usage_chunk["choices"] == []
    assert usage_chunk["usage"]["total_tokens"] == (
        usage_chunk["usage"]["prompt_tokens"] + usage_chunk["usage"]["completion_tokens"])
    reply = assemble(events)
    assert reply["content"] == "hello there, grid"
    assert reply["content_chunks"] >= 2
    assert reply["finish"] == "stop" and not reply["tool_calls"]


def test_usage_chunk_only_when_asked(mock_llm):
    status, _, raw = http("POST", mock_llm + "/chat/completions",
                          {"model": "mock-1", "stream": True, "messages": [user("hi")]})
    assert status == 200
    events = sse_events(raw)
    assert events[-1] == "[DONE]"
    assert all(ev == "[DONE]" or "usage" not in ev for ev in events)


def test_echo_without_stream(mock_llm):
    status, headers, raw = chat(mock_llm, [user("plain json please")], stream=False)
    assert status == 200 and headers["Content-Type"].startswith("application/json")
    body = json.loads(raw)
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"] == {"role": "assistant", "content": "plain json please"}
    assert body["choices"][0]["finish_reason"] == "stop"
    assert body["usage"]["prompt_tokens"] > 0


def test_say_is_the_exact_final_text(mock_llm):
    assert stream_chat(mock_llm, [user("!say Greetings, USER.")])["content"] == "Greetings, USER."


# ----------------------------------------------------------------------------- HTTP: tools

def test_sequential_tools_then_quote_of_last_result(mock_llm):
    messages = [user('!tool shell_exec {"command": "echo tron grid online"}\n'
                     '!tool file_read {"path": "/tmp/x"}')]
    first = stream_chat(mock_llm, messages)
    assert first["finish"] == "tool_calls" and first["content"] == ""
    assert len(first["tool_calls"]) == 1
    call = first["tool_calls"][0]
    assert call["name"] == "shell_exec" and call["id"].startswith("call_")
    assert json.loads(call["arguments"]) == {"command": "echo tron grid online"}
    assert first["arg_chunks"] >= 2, "tool arguments must be split across chunks"

    messages = follow(messages, first, ["exit code 0\ntron grid online"])
    second = stream_chat(mock_llm, messages)
    assert [c["name"] for c in second["tool_calls"]] == ["file_read"]

    long_result = "R" * 500
    messages = follow(messages, second, [long_result])
    final = stream_chat(mock_llm, messages)
    assert final["finish"] == "stop" and not final["tool_calls"]
    assert final["content"] == "Done. Last tool result: " + "R" * 300


def test_tools_without_stream(mock_llm):
    messages = [user('!think hmm\n!tool shell_exec {"command": "ls"}')]
    status, _, raw = chat(mock_llm, messages, stream=False)
    assert status == 200
    choice = json.loads(raw)["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["content"] is None
    assert choice["message"]["reasoning_content"] == "hmm"
    fn = choice["message"]["tool_calls"][0]["function"]
    assert fn["name"] == "shell_exec" and json.loads(fn["arguments"]) == {"command": "ls"}


def test_parallel_emits_two_calls_in_one_turn(mock_llm):
    messages = [user('!parallel !tool file_read {"path": "a"}\n'
                     '!tool file_read {"path": "b"}\n'
                     '!tool shell_exec {"command": "true"}\n'
                     '!say finished')]
    first = stream_chat(mock_llm, messages)
    assert [json.loads(c["arguments"])["path"] for c in first["tool_calls"]] == ["a", "b"]
    assert first["tool_calls"][0]["id"] != first["tool_calls"][1]["id"]
    messages = follow(messages, first, ["A", "B"])
    second = stream_chat(mock_llm, messages)
    assert [c["name"] for c in second["tool_calls"]] == ["shell_exec"]
    messages = follow(messages, second, ["exit code 0"])
    assert stream_chat(mock_llm, messages)["content"] == "finished"


def test_think_streams_reasoning_before_content_and_before_tool_calls(mock_llm):
    status, _, raw = chat(mock_llm, [user("!think first I consider the grid\n!say answer")])
    assert status == 200
    kinds = []
    for ev in sse_events(raw):
        if ev == "[DONE]" or not ev["choices"]:
            continue
        delta = ev["choices"][0]["delta"]
        if delta.get("reasoning_content"):
            kinds.append("r")
        elif delta.get("content"):
            kinds.append("c")
    assert "r" in kinds and "c" in kinds
    assert kinds.index("c") > max(i for i, k in enumerate(kinds) if k == "r")

    reply = stream_chat(mock_llm, [user("!think pick a tool\n!tool shell_exec {}")])
    assert reply["reasoning"] == "pick a tool" and reply["tool_calls"]


def test_toolraw_sends_arguments_verbatim(mock_llm):
    reply = stream_chat(mock_llm, [user("!toolraw shell_exec {oops")])
    assert reply["tool_calls"][0]["arguments"] == "{oops"


def test_bad_directive_is_reported_as_text(mock_llm):
    reply = stream_chat(mock_llm, [user("!tool shell_exec {broken")])
    assert not reply["tool_calls"]
    assert reply["content"].startswith("mock_llm: bad JSON for !tool shell_exec")


def test_new_user_message_restarts_the_script(mock_llm):
    messages = [user("!tool shell_exec {}\n!tool file_list {}")]
    first = stream_chat(mock_llm, messages)
    messages = follow(messages, first, ["ok"]) + [user("actually, stop")]
    assert stream_chat(mock_llm, messages)["content"] == "actually, stop"


def test_forced_tool_choice_calls_that_tool_once(mock_llm):
    tools = [{"type": "function", "function": {
        "name": "ping", "description": "test",
        "parameters": {"type": "object", "required": ["value", "count", "mode"],
                       "properties": {"value": {"type": "string"},
                                      "count": {"type": "integer"},
                                      "mode": {"type": "string", "enum": ["fast", "slow"]},
                                      "optional": {"type": "string"}}}}}]
    messages = [user("Call the ping tool.")]
    for choice in ("required", {"type": "function", "function": {"name": "ping"}}):
        first = stream_chat(mock_llm, messages, tools=tools, tool_choice=choice)
        assert [c["name"] for c in first["tool_calls"]] == ["ping"]
        assert json.loads(first["tool_calls"][0]["arguments"]) == {
            "value": "test", "count": 1, "mode": "fast"}
        after = follow(messages, first, ["pong"])
        final = stream_chat(mock_llm, after, tools=tools, tool_choice=choice)
        assert not final["tool_calls"] and "pong" in final["content"]
    auto = stream_chat(mock_llm, messages, tools=tools, tool_choice="auto")
    assert not auto["tool_calls"] and auto["content"] == "Call the ping tool."


def test_single_offered_tool_named_in_backticks_is_called(mock_llm):
    ping = {"type": "function", "function": {
        "name": "ping", "parameters": {"type": "object", "required": ["value"],
                                       "properties": {"value": {"type": "string"}}}}}
    other = {"type": "function", "function": {"name": "pong", "parameters": {"type": "object"}}}
    messages = [user('Call the `ping` tool now with value "ok". Do not answer in text.')]
    probe = stream_chat(mock_llm, messages, tools=[ping])
    assert [c["name"] for c in probe["tool_calls"]] == ["ping"]
    assert json.loads(probe["tool_calls"][0]["arguments"]) == {"value": "test"}
    assert not stream_chat(mock_llm, messages, tools=[ping, other])["tool_calls"]
    assert not stream_chat(mock_llm, messages, tools=[ping], tool_choice="none")["tool_calls"]
    assert not stream_chat(mock_llm, [user("!say use `ping`")], tools=[ping])["tool_calls"]
    assert not stream_chat(mock_llm, [user("no tool named here")], tools=[ping])["tool_calls"]


# ----------------------------------------------------------------------------- HTTP: failures, pacing

def test_error_fails_once_then_succeeds(mock_llm):
    messages = [user("!error 503\n!say recovered")]
    status, _, raw = chat(mock_llm, messages)
    assert status == 503
    assert json.loads(raw)["error"]["type"] == "server_error"
    status, _, raw = chat(mock_llm, messages)
    assert status == 200
    assert assemble(sse_events(raw))["content"] == "recovered"


def test_error_with_a_count_and_rate_limit_type(mock_llm):
    messages = [user("!error 429 2\n!say through")]
    assert [chat(mock_llm, messages)[0] for _ in range(3)] == [429, 429, 200]
    mock_llm.reset()
    time.sleep(0.05)
    status, _, raw = chat(mock_llm, messages)
    assert status == 429 and json.loads(raw)["error"]["type"] == "rate_limit_error"


def test_error_only_hits_the_first_request_of_a_script(mock_llm):
    messages = [user("!error 500\n!tool shell_exec {}\n!say fin")]
    assert chat(mock_llm, messages)[0] == 500
    first = stream_chat(mock_llm, messages)
    assert first["tool_calls"]
    assert stream_chat(mock_llm, follow(messages, first, ["ok"]))["content"] == "fin"


def test_slow_spreads_the_stream_over_time(mock_llm):
    started = time.monotonic()
    reply = stream_chat(mock_llm, [user("!slow 0.8\n!say slow but steady wins the race")])
    elapsed = time.monotonic() - started
    assert reply["content"] == "slow but steady wins the race"
    assert 0.7 <= elapsed < 5


def test_slow_stream_survives_a_client_that_hangs_up(mock_llm):
    import socket
    body = json.dumps({"model": "mock-1", "stream": True,
                       "messages": [user("!slow 3\n!say " + "word " * 40)]}).encode()
    sock = socket.create_connection((mock_llm.host, mock_llm.port), timeout=5)
    sock.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\n"
                 b"Content-Type: application/json\r\nContent-Length: "
                 + str(len(body)).encode() + b"\r\n\r\n" + body)
    assert b"200 OK" in sock.recv(4096)
    sock.close()
    time.sleep(0.3)
    assert stream_chat(mock_llm, [user("still alive?")])["content"] == "still alive?"


def test_malformed_requests_get_openai_style_400(mock_llm):
    req = urllib.request.Request(mock_llm + "/chat/completions", data=b"{nope", method="POST")
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=10)
    assert err.value.code == 400
    assert "error" in json.loads(err.value.read())
    status, _, raw = http("POST", mock_llm + "/chat/completions", {"model": "mock-1"})
    assert status == 400 and json.loads(raw)["error"]["type"] == "invalid_request_error"


# ----------------------------------------------------------------------------- recording, auth, CLI

def test_requests_are_recorded_and_resettable(mock_llm):
    assert mock_llm.requests == []
    http("POST", mock_llm + "/chat/completions",
         {"model": "mock-1", "stream": False, "messages": [user("remember me")]},
         headers={"Authorization": "Bearer sk-test"})
    assert mock_llm.requests[0]["messages"][0]["content"] == "remember me"
    assert mock_llm.records[0]["authorization"] == "Bearer sk-test"
    status, _, raw = http("GET", mock_llm.root + "/_mock/requests")
    assert status == 200 and len(json.loads(raw)["requests"]) == 1
    status, _, _ = http("POST", mock_llm.root + "/_mock/reset", {})
    assert status == 200 and mock_llm.requests == []


def test_api_key_is_enforced_when_configured():
    from conftest import start_mock_llm
    handle, stop = start_mock_llm(api_key="sk-grid")
    try:
        assert chat(handle, [user("hi")])[0] == 401
        assert http("GET", handle + "/models")[0] == 401
        status, _, _ = http("POST", handle + "/chat/completions",
                            {"model": "mock-1", "messages": [user("hi")]},
                            headers={"Authorization": "Bearer sk-grid"})
        assert status == 200
    finally:
        stop()


# ----------------------------------------------------------------------------- newer-OpenAI behaviour

def test_reject_max_tokens_and_temperature_options():
    from conftest import start_mock_llm
    handle, stop = start_mock_llm(reject_max_tokens=True, reject_temperature=True)
    try:
        status, _, raw = chat(handle, [user("!say hi")], stream=False, max_tokens=100)
        error = json.loads(raw)["error"]
        assert status == 400 and error["param"] == "max_tokens" and error["code"] == "unsupported_parameter"
        assert "max_completion_tokens" in error["message"]
        status, _, raw = chat(handle, [user("!say hi")], stream=False, max_completion_tokens=100, temperature=0.2)
        assert status == 400 and json.loads(raw)["error"]["param"] == "temperature"
        status, _, raw = chat(handle, [user("!say hi")], stream=False, max_completion_tokens=100, temperature=1)
        assert status == 200 and json.loads(raw)["choices"][0]["message"]["content"] == "hi"
    finally:
        stop()


def test_max_tokens_is_accepted_by_default(mock_llm):
    assert chat(mock_llm, [user("!say hi")], stream=False, max_tokens=100, temperature=0.2)[0] == 200


# ----------------------------------------------------------------------------- Anthropic mode

ANTHROPIC = {"x-api-key": "sk-ant-test", "anthropic-version": "2026-10-21"}


def messages(base, body_messages, stream=False, headers=ANTHROPIC, **extra):
    body = {"model": "mock-1", "max_tokens": 1024, "messages": body_messages, "stream": stream}
    body.update(extra)
    return http("POST", base + "/messages", {k: v for k, v in body.items() if v is not None}, headers)


def anthropic_events(raw):
    """``[(event name, data)]`` of an Anthropic SSE body; the name must equal ``data.type``."""
    out = []
    for block in raw.decode("utf-8").split("\n\n"):
        lines = block.split("\n")
        names = [ln[6:].strip() for ln in lines if ln.startswith("event:")]
        data = [ln[5:].lstrip() for ln in lines if ln.startswith("data:")]
        if not data:
            continue
        payload = json.loads("\n".join(data))
        assert names == [payload["type"]]
        out.append(payload)
    return out


def test_anthropic_plain_message_shape(mock_llm):
    status, _, raw = messages(mock_llm, [user("!think hmm\n!say Hello there")], system="Be nice.")
    reply = json.loads(raw)
    assert status == 200
    assert (reply["type"], reply["role"], reply["stop_reason"], reply["model"]) == ("message", "assistant", "end_turn", "mock-1")
    assert reply["content"] == [{"type": "thinking", "thinking": "hmm", "signature": "sig_mock"},
                                {"type": "text", "text": "Hello there"}]
    assert set(reply["usage"]) == {"input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"}
    assert mock_llm.records[-1]["x_api_key"] == "sk-ant-test"
    assert mock_llm.records[-1]["anthropic_version"] == "2026-10-21"


def test_anthropic_stream_events_and_tool_round_trip(mock_llm):
    tools = [{"name": "shell_exec", "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}}}]
    script = user('!think Plan it.\n!tool shell_exec {"command": "echo hi there"}\n!say finished')
    status, headers, raw = messages(mock_llm, [script], stream=True, tools=tools)
    assert status == 200 and headers["Content-Type"].startswith("text/event-stream")
    events = anthropic_events(raw)
    kinds = [e["type"] for e in events]
    assert kinds[:2] == ["message_start", "ping"] and kinds[-2:] == ["message_delta", "message_stop"]
    assert events[0]["message"]["usage"]["input_tokens"] > 0
    starts = [e["content_block"] for e in events if e["type"] == "content_block_start"]
    assert [b["type"] for b in starts] == ["thinking", "tool_use"]
    assert starts[1]["name"] == "shell_exec" and starts[1]["input"] == {} and starts[1]["id"].startswith("toolu_")
    deltas = [e["delta"] for e in events if e["type"] == "content_block_delta"]
    assert "".join(d["thinking"] for d in deltas if d["type"] == "thinking_delta") == "Plan it."
    assert [d["signature"] for d in deltas if d["type"] == "signature_delta"] == ["sig_mock"]
    pieces = [d["partial_json"] for d in deltas if d["type"] == "input_json_delta"]
    assert len(pieces) > 1 and json.loads("".join(pieces)) == {"command": "echo hi there"}
    assert events[-2]["delta"]["stop_reason"] == "tool_use" and events[-2]["usage"]["output_tokens"] > 0
    assert kinds.count("content_block_stop") == 2

    history = [script,
               {"role": "assistant", "content": [{"type": "tool_use", "id": starts[1]["id"], "name": "shell_exec",
                                                  "input": {"command": "echo hi there"}}]},
               {"role": "user", "content": [{"type": "tool_result", "tool_use_id": starts[1]["id"], "content": "hi there"},
                                            {"type": "text", "text": "Screenshot:"},
                                            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"}}]}]
    status, _, raw = messages(mock_llm, history, tools=tools)
    assert status == 200 and json.loads(raw)["content"][-1] == {"type": "text", "text": "finished"}
    # without !say the last tool result is quoted, exactly like the chat-completions endpoint
    history[0] = user('!tool shell_exec {"command": "echo hi there"}')
    assert json.loads(messages(mock_llm, history, tools=tools)[2])["content"][0]["text"] == "Done. Last tool result: hi there"


def test_anthropic_parallel_and_raw_arguments(mock_llm):
    status, _, raw = messages(mock_llm, [user('!parallel\n!tool a {"x": 1}\n!tool b {}')])
    reply = json.loads(raw)
    assert [(b["type"], b["name"], b["input"]) for b in reply["content"]] == [("tool_use", "a", {"x": 1}), ("tool_use", "b", {})]
    assert reply["stop_reason"] == "tool_use"
    events = anthropic_events(messages(mock_llm, [user('!toolraw a {"x": ')], stream=True)[2])
    assert "".join(e["delta"]["partial_json"] for e in events if e["type"] == "content_block_delta") == '{"x":'


def test_anthropic_requires_key_and_version(mock_llm):
    status, _, raw = messages(mock_llm, [user("hi")], headers={"anthropic-version": "2026-10-21"})
    assert status == 401 and json.loads(raw) == {"type": "error", "request_id": "req_mock", "error": {
        "type": "authentication_error", "message": "invalid x-api-key"}}
    status, _, raw = messages(mock_llm, [user("hi")], headers={"x-api-key": "k"})
    assert status == 400 and "anthropic-version" in json.loads(raw)["error"]["message"]
    # an OpenAI-style bearer token is not an Anthropic key
    assert messages(mock_llm, [user("hi")], headers={"Authorization": "Bearer k", "anthropic-version": "2026-10-21"})[0] == 401


def test_anthropic_key_must_match_when_configured():
    from conftest import start_mock_llm
    handle, stop = start_mock_llm(api_key="sk-grid")
    try:
        assert messages(handle, [user("hi")])[0] == 401
        good = dict(ANTHROPIC, **{"x-api-key": "sk-grid"})
        assert messages(handle, [user("hi")], headers=good)[0] == 200
        assert http("GET", handle + "/models", headers=ANTHROPIC)[0] == 401
        status, _, raw = http("GET", handle + "/models", headers=good)
        listing = json.loads(raw)
        assert status == 200 and [m["id"] for m in listing["data"]] == ["mock-1"]
        assert (listing["has_more"], listing["last_id"], listing["data"][0]["type"]) == (False, "mock-1", "model")
        assert listing["data"][0]["max_input_tokens"] > 0
    finally:
        stop()


@pytest.mark.parametrize("change, needle", [
    ({"max_tokens": None}, "max_tokens"),
    ({"temperature": 0.5}, "temperature"),
    ({"top_p": 0.9}, "top_p"),
    ({"system": [{"type": "text", "text": ""}]}, "system"),
    ({"reasoning_effort": "high"}, "reasoning_effort: Extra inputs are not permitted"),
    ({"max_completion_tokens": 4096}, "max_completion_tokens: Extra inputs are not permitted"),
    ({"stream_options": {"include_usage": True}}, "stream_options: Extra inputs"),
    ({"max_tokens": 2000000}, "2000000 > 64000"),
    ({"tools": [{"name": "bad name!", "input_schema": {"type": "object"}}]}, "tools.0.custom.name"),
    ({"tools": [{"name": "x" * 65, "input_schema": {"type": "object"}}]}, "tools.0.custom.name"),
    ({"tools": [{"name": "same", "input_schema": {"type": "object"}},
                {"name": "same", "input_schema": {"type": "object"}}]}, "Tool names must be unique"),
    ({"messages": [{"role": "user", "content": "a"},
                   {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "x", "input": {}}]},
                   {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "r"}]},
                   {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "x", "input": {}}]},
                   {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "r"}]}]},
     "messages.3.content.0: `tool_use` ids must be unique"),
    ({"messages": [{"role": "user", "content": "a"},
                   {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "x", "input": {}},
                                                     {"type": "tool_use", "id": "t1", "name": "x", "input": {}}]},
                   {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "r"}]}]},
     "ids must be unique"),
    ({"tools": [{"type": "function", "function": {"name": "x"}}]}, "tools.0"),
    ({"messages": []}, "at least one message"),
    ({"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}]}, "role"),
    ({"messages": [{"role": "assistant", "content": "hi"}]}, "first message"),
    ({"messages": [{"role": "user", "content": "a"}, {"role": "user", "content": "b"}]}, "alternate"),
    ({"messages": [{"role": "user", "content": ""}]}, "non-empty"),
    ({"messages": [{"role": "user", "content": [{"type": "text", "text": " "}]}]}, "non-whitespace"),
    ({"messages": [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]}, "prefill"),
    ({"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}}]}]}, "unknown content block"),
    ({"messages": [{"role": "user", "content": "a"},
                   {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "x", "input": {}}]},
                   {"role": "user", "content": "no result"}]}, "without tool_result"),
    ({"messages": [{"role": "user", "content": "a"},
                   {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "x", "input": {}}]},
                   {"role": "user", "content": [{"type": "text", "text": "first"},
                                                {"type": "tool_result", "tool_use_id": "t1", "content": "r"}]}]}, "must come first"),
    ({"messages": [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "nope", "content": "r"}]}]}, "unexpected tool_use_id"),
    ({"messages": [{"role": "user", "content": "a"},
                   {"role": "assistant", "content": [{"type": "tool_use", "id": "bad id!", "name": "x", "input": {}}]},
                   {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "bad id!"}]}]}, "invalid tool_use"),
])
def test_anthropic_rejects_what_the_real_api_rejects(mock_llm, change, needle):
    body = {"messages": [user("hi")]}
    body.update(change)
    status, _, raw = messages(mock_llm, body.pop("messages"), **body)
    error = json.loads(raw)
    assert status == 400 and error["type"] == "error" and error["error"]["type"] == "invalid_request_error"
    assert needle in error["error"]["message"]


def test_anthropic_old_api_version_accepts_temperature(mock_llm):
    old = dict(ANTHROPIC, **{"anthropic-version": "2023-06-01"})
    assert messages(mock_llm, [user("hi")], headers=old, temperature=0.5)[0] == 200


def test_anthropic_scripted_errors_use_the_anthropic_shape(mock_llm):
    status, _, raw = messages(mock_llm, [user("!error 529 2\n!say ok")])
    assert status == 529 and json.loads(raw)["error"]["type"] == "overloaded_error"
    assert messages(mock_llm, [user("!error 529 2\n!say ok")])[0] == 529
    status, _, raw = messages(mock_llm, [user("!error 529 2\n!say ok")])
    assert status == 200 and json.loads(raw)["content"][0]["text"] == "ok"
    assert json.loads(messages(mock_llm, [user("!error 429\n!say x")])[2])["error"]["type"] == "rate_limit_error"


def test_runs_as_a_standalone_script(free_port):
    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, str(REPO_ROOT / "scripts" / "mock_llm.py"), "--port", str(port)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        base = "http://127.0.0.1:%d/v1" % port
        deadline = time.monotonic() + 15
        while True:
            try:
                status, _, raw = http("GET", base + "/models", timeout=2)
                break
            except OSError:
                if time.monotonic() > deadline or proc.poll() is not None:
                    raise
                time.sleep(0.1)
        assert status == 200 and json.loads(raw)["data"][0]["id"] == "mock-1"
        assert stream_chat(base, [user("!say standalone")])["content"] == "standalone"
    finally:
        proc.terminate()
        proc.wait(10)


def test_anthropic_accepts_the_fields_the_messages_api_has(mock_llm):
    status, _, raw = messages(mock_llm, [user("!say hi")], max_tokens=64000, thinking={"type": "adaptive"},
                              output_config={"effort": "low"}, cache_control={"type": "ephemeral"},
                              tools=[{"name": "a-b_C1", "input_schema": {"type": "object"}},
                                     {"name": "x" * 64, "input_schema": {"type": "object"}}])
    assert status == 200, raw
