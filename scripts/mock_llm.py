#!/usr/bin/env python3
"""mock_llm — a scripted fake LLM for CYBERTRON tests: OpenAI-compatible Chat Completions and
the Anthropic Messages API, from one server and one script language.

    python3 scripts/mock_llm.py [--host 127.0.0.1] [--port 8099] [--api-key KEY]
                                [--reject-max-tokens] [--reject-temperature]

Endpoints (each also served without the ``/v1`` prefix):

    GET  /v1/models              -> lists the single model ``mock-1`` (in the Anthropic list
                                    shape when the request carries ``anthropic-version``)
    POST /v1/chat/completions    -> streaming (SSE) or plain JSON, with tool calls
    POST /v1/messages            -> the same turns in the Anthropic Messages wire format
                                    (see "Anthropic mode" below)
    POST /v1/audio/transcriptions -> speech to text: multipart ``file`` + ``model`` (+ ``language``)
                                    -> ``{"text": "mock transcription of <n> bytes"}`` (not recorded)
    GET  /_mock/requests         -> every chat request received so far (for assertions); each
                                    entry has ``images``: one record per image part of the
                                    request, see "Recorded images" below
    POST /_mock/reset            -> forget recorded requests and ``!error`` counters

The reply is decided purely from the request's message list. The *script* is the last
``user`` message that is not a picture fed back from a tool call (a message with image parts
whose text starts with ``Screenshot`` or ``Image(s) from the tool call``); a user message that
carries pictures the user attached is a script like any other. Every line of it that starts
with ``!`` is a directive:

    !tool <name> <json-args>     one tool call per assistant turn. Several ``!tool`` lines
                                 are sequential steps: after each tool result the next
                                 directive is issued. JSON args may be omitted ({}).
    !toolraw <name> <raw text>   like ``!tool`` but the argument string is sent verbatim
                                 (lets a test feed the agent malformed JSON arguments).
    !parallel                    the next two ``!tool`` directives are emitted together in
                                 ONE assistant turn. Works on its own line or as a prefix:
                                 ``!parallel !tool a {...}`` followed by ``!tool b {...}``.
    !think <text>                emit ``reasoning_content`` before anything else, each turn.
    !slow <seconds>              spread each streamed turn over about that many seconds.
    !error <status> [times]      the first request of the script fails with that HTTP status
                                 ``times`` times (default 1), then succeeds.
    !say <text>                  the final assistant text (several lines are joined).

When the tool steps are exhausted the final text is the ``!say`` text if one was given,
otherwise ``Done. Last tool result: `` followed by the first 300 characters of the last
tool result. A script with no directive at all is echoed back verbatim. If the request
forces a tool through ``tool_choice`` and the script has no ``!tool`` step, the forced tool
is called once with arguments synthesised from its JSON schema; the same happens when the
request offers exactly one tool and a directive-free message names it in backticks (the
shape of a provider "can you call tools?" probe).

Messages between programs: a run that one of them starts begins with a notice of the server
(``[Team inbox] ...``), which holds no script. The script is then the block

    ```mock-team
    !tool team_inbox {}
    !tool team_reply {"message_id": "$REQUEST", "outcome": "answered", "text": "42"}
    !say done
    ```

in the system prompt, which a program has when its IDENTITY.md contains the block. ``"$REQUEST"``
stands for the number of the newest request the model has read in this run; while there is none,
the script ends at the step that needs it. Without a block the notice is echoed like any text.

The step to issue is ``number of assistant tool-call turns after the script message``, so
the server keeps no conversation state. The one exception is ``!error``, which has to
remember how often it already failed a given script; that counter is keyed on a hash of
the conversation up to the script message.

Anthropic mode (``POST /v1/messages``, and ``GET /v1/models`` with ``anthropic-version``):
requests need a non-empty ``x-api-key`` (equal to ``--api-key`` when one is set) and an
``anthropic-version`` header. The body is checked the way the real API checks it — ``max_tokens``
is required and at most 64000 (the cap the model list advertises), top-level fields the Messages
API does not have are refused (``<field>: Extra inputs are not permitted``), tool names match
``^[a-zA-Z0-9_-]{1,64}$`` and are unique, roles alternate starting with ``user``, no empty text
blocks, every ``tool_use`` has an id that is unique in the whole conversation and is
answered by ``tool_result`` blocks at the start of the next message, the conversation does not
end with an assistant turn, and from version ``2026-10-21`` on ``temperature`` / ``top_p`` /
``top_k`` are refused — and a violation is a 400 ``invalid_request_error``. The texts of these
400s are the mock's own where the real wording is not documented; the client must not depend
on them. The script is read
from the last user message that is not tool picture feedback; ``!think`` becomes a ``thinking`` block,
``!tool`` a ``tool_use`` block (``!toolraw`` streams its text verbatim as ``input_json_delta``).
``!error`` answers in the Anthropic error shape (529 = ``overloaded_error``).

Recorded images: every entry of ``GET /_mock/requests`` lists the image parts the request
carried, in both protocols (``image_url`` / ``input_image`` parts with a ``data:`` URL, and
Anthropic ``image`` blocks, also inside ``tool_result`` content), in request order:
``{"message": index into messages, "role", "media_type", "bytes" (decoded size), "sha256" (of
the decoded bytes), "source": "base64" | "url", "tool_result": bool}``. The base64 text itself
stays in ``body``. A test asserts on what a model was really sent without decoding anything.

``--reject-max-tokens`` makes the chat-completions endpoint behave like newer OpenAI models: a
request with ``max_tokens`` gets the 400 that tells the client to use ``max_completion_tokens``.
``--reject-temperature`` does the same for a ``temperature`` other than 1.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import hashlib
import json
import math
import re
import time
import uuid
from typing import Any

from aiohttp import web

MODEL_ID = "mock-1"
RESULT_QUOTE_CHARS = 300
CONTENT_CHUNK = 7          # characters per streamed content piece
ARGS_CHUNK = 5             # characters per streamed tool-argument piece
MAX_PIECES = 48            # long texts are streamed in at most this many pieces
MAX_SLOW_SECONDS = 600.0
MAX_RECORDED = 500

K_REQUESTS = web.AppKey("mock_requests", list)
K_ERRORS = web.AppKey("mock_error_counts", dict)
K_API_KEY = web.AppKey("mock_api_key", str)
K_STRICT = web.AppKey("mock_strict", dict)
ANTHROPIC_NO_SAMPLING_FROM = "2026-10-21"
ANTHROPIC_MAX_TOKENS = 64000            # the output cap the model list advertises for every model
# Top-level fields of a Messages request. Anything else is a 400, as on the real API: a field of
# the chat-completions dialect (reasoning_effort, max_completion_tokens…) must not get through.
ANTHROPIC_FIELDS = frozenset((
    "model", "max_tokens", "messages", "system", "stream", "tools", "tool_choice", "metadata",
    "stop_sequences", "temperature", "top_p", "top_k", "thinking", "output_config", "cache_control",
    "service_tier", "container", "context_management", "mcp_servers", "speed", "inference_geo"))
ANTHROPIC_TOOL_NAME = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"


# --------------------------------------------------------------------------- script parsing

class ToolStep:
    """One scripted tool call."""

    __slots__ = ("name", "arguments")

    def __init__(self, name: str, arguments: str):
        self.name = name
        self.arguments = arguments      # the exact string sent as function.arguments


class Script:
    """Directives parsed out of the script message."""

    def __init__(self) -> None:
        self.steps: list[list[ToolStep]] = []   # each step is one assistant turn
        self.think: str = ""
        self.slow: float = 0.0
        self.error_status: int = 0
        self.error_times: int = 1
        self.say: str | None = None
        self.plain: str = ""                    # non-directive text
        self.problems: list[str] = []
        self.has_directive = False


def text_of(content: Any) -> str:
    """Flatten an OpenAI message ``content`` (string, parts list or None) to text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for part in content:
            if isinstance(part, str):
                out.append(part)
            elif isinstance(part, dict):
                if part.get("type") in ("text", "input_text") and isinstance(part.get("text"), str):
                    out.append(part["text"])
        return "\n".join(out)
    return str(content)


IMAGE_PART_TYPES = ("image_url", "input_image", "image")
FEEDBACK_PREFIXES = ("Screenshot", "Image(s) from the tool call")
TEAM_NOTICE = "[Team inbox]"
TEAM_BLOCK = re.compile(r"^```mock-team[ \t]*\n(.*?)^```[ \t]*$", re.M | re.S)
TEAM_REQUEST = re.compile(r'^\{"message_id": (\d+), .*"answer_with": ', re.M)
REQUEST_PLACE = '"$REQUEST"'


def is_image_message(msg: dict) -> bool:
    """True for a user message that feeds a tool's picture back for vision (a screenshot, an
    image_view result): image parts, and no text or text that names the tool calls. A message
    with pictures the user attached has the user's own text and is not one of these."""
    content = msg.get("content")
    if not isinstance(content, list):
        return False
    if not any(isinstance(p, dict) and p.get("type") in IMAGE_PART_TYPES for p in content):
        return False
    text = text_of(content).strip()
    return not text or text.startswith(FEEDBACK_PREFIXES)


def _image_record(index: int, role: Any, source: str, media: str, data: Any, nested: bool) -> dict:
    record: dict[str, Any] = {"message": index, "role": role, "media_type": media, "source": source,
                              "bytes": 0, "sha256": "", "tool_result": nested}
    if source == "base64" and isinstance(data, str):
        try:
            raw = base64.b64decode(data, validate=False)
        except (binascii.Error, ValueError):
            raw = b""
        record["bytes"] = len(raw)
        record["sha256"] = hashlib.sha256(raw).hexdigest() if raw else ""
    return record


def _url_record(index: int, role: Any, url: Any, nested: bool = False) -> dict:
    if isinstance(url, dict):
        url = url.get("url")
    url = str(url or "")
    if url.startswith("data:") and ";base64," in url:
        head, data = url[5:].split(";base64,", 1)
        return _image_record(index, role, "base64", head.split(";")[0].lower(), data, nested)
    return _image_record(index, role, "url", "", None, nested)


def image_parts(body: dict) -> list[dict]:
    """One record per image part of a request, chat-completions or Messages format."""
    out: list[dict] = []

    def walk(index: int, role: Any, content: Any, nested: bool) -> None:
        for part in content if isinstance(content, list) else []:
            if not isinstance(part, dict):
                continue
            kind = part.get("type")
            if kind in ("image_url", "input_image"):
                out.append(_url_record(index, role, part.get("image_url") or part.get("url"), nested))
            elif kind == "image":
                source = part.get("source") if isinstance(part.get("source"), dict) else {}
                if source.get("type") == "base64":
                    out.append(_image_record(index, role, "base64", str(source.get("media_type") or ""),
                                             source.get("data"), nested))
                else:
                    out.append(_image_record(index, role, "url", "", None, nested))
            elif kind == "tool_result":
                walk(index, role, part.get("content"), True)

    for index, msg in enumerate(body.get("messages") if isinstance(body.get("messages"), list) else []):
        if isinstance(msg, dict):
            walk(index, msg.get("role"), msg.get("content"), False)
    return out


def find_script_index(messages: list) -> int:
    """Index of the last real user message, or -1."""
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if isinstance(m, dict) and m.get("role") == "user" and not is_image_message(m):
            return i
    return -1


def team_script(messages: list) -> str | None:
    """The script of a program for the runs that other programs start, from its system prompt."""
    for m in messages:
        found = TEAM_BLOCK.search(text_of(m.get("content"))) if m.get("role") == "system" else None
        if found:
            return found.group(1)
    return None


def newest_request(messages: list) -> str | None:
    """The number of the newest message in the tool results that wants an answer."""
    found = [n for m in messages if m.get("role") == "tool" for n in TEAM_REQUEST.findall(text_of(m.get("content")))]
    return found[-1] if found else None


def _parse_tool(rest: str, raw: bool, script: Script) -> ToolStep | None:
    rest = rest.strip()
    if not rest:
        script.problems.append("!tool needs a tool name")
        return None
    parts = rest.split(None, 1)
    name = parts[0]
    arg_text = parts[1].strip() if len(parts) > 1 else ""
    if raw:
        return ToolStep(name, arg_text)
    if not arg_text:
        return ToolStep(name, "{}")
    try:
        parsed = json.loads(arg_text)
    except ValueError as exc:
        script.problems.append("bad JSON for !tool %s: %s" % (name, exc))
        return None
    if not isinstance(parsed, dict):
        script.problems.append("arguments for !tool %s must be a JSON object" % name)
        return None
    return ToolStep(name, json.dumps(parsed, ensure_ascii=False))


def parse_script(text: str) -> Script:
    script = Script()
    plain: list[str] = []
    say: list[str] = []
    flat: list[tuple[ToolStep, bool]] = []      # (step, starts a parallel pair)
    pending_parallel = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith("!"):
            plain.append(raw_line)
            continue
        word, _, rest = line.partition(" ")
        word = word.lower()
        rest = rest.strip()

        if word == "!parallel":
            script.has_directive = True
            pending_parallel = True
            if not rest:
                continue
            word, _, rest = rest.partition(" ")
            word = word.lower()
            rest = rest.strip()
            if word not in ("!tool", "!toolraw"):
                script.problems.append("!parallel must be followed by !tool")
                continue

        if word in ("!tool", "!toolraw"):
            script.has_directive = True
            step = _parse_tool(rest, word == "!toolraw", script)
            if step is not None:
                flat.append((step, pending_parallel))
            pending_parallel = False
        elif word == "!think":
            script.has_directive = True
            script.think = (script.think + "\n" + rest).strip() if script.think else rest
        elif word == "!slow":
            script.has_directive = True
            num, _, tail = rest.partition(" ")
            try:
                script.slow = min(max(float(num), 0.0), MAX_SLOW_SECONDS)
            except ValueError:
                script.problems.append("!slow needs a number of seconds")
            if tail.strip():
                plain.append(tail.strip())
        elif word == "!error":
            script.has_directive = True
            bits = rest.split()
            try:
                status = int(bits[0])
                if not 400 <= status <= 599:
                    raise ValueError
                script.error_status = status
                script.error_times = max(1, int(bits[1])) if len(bits) > 1 else 1
            except (ValueError, IndexError):
                script.problems.append("!error needs an HTTP status between 400 and 599")
        elif word == "!say":
            script.has_directive = True
            say.append(rest)
        else:
            plain.append(raw_line)      # "!wow" and friends are just text

    if pending_parallel:
        script.problems.append("!parallel has no !tool after it")

    i = 0
    while i < len(flat):
        step, parallel = flat[i]
        if parallel and i + 1 < len(flat):
            script.steps.append([step, flat[i + 1][0]])
            i += 2
        else:
            if parallel:
                script.problems.append("!parallel needs two !tool directives")
            script.steps.append([step])
            i += 1

    if say:
        script.say = "\n".join(say)
    script.plain = "\n".join(plain).strip()
    return script


# --------------------------------------------------------------------------- deciding a turn

class Turn:
    """What the assistant says in this response."""

    def __init__(self) -> None:
        self.reasoning: str = ""
        self.content: str = ""
        self.tool_calls: list[dict] = []
        self.slow: float = 0.0
        self.error_status: int = 0
        self.error_times: int = 0
        self.error_key: str = ""

    @property
    def finish_reason(self) -> str:
        return "tool_calls" if self.tool_calls else "stop"


def _new_call(name: str, arguments: str) -> dict:
    return {"id": "call_" + uuid.uuid4().hex[:24], "type": "function",
            "function": {"name": name, "arguments": arguments}}


def _sample_value(schema: Any) -> Any:
    """A minimal value satisfying a JSON schema fragment."""
    if not isinstance(schema, dict):
        return "test"
    if "default" in schema:
        return schema["default"]
    if isinstance(schema.get("enum"), list) and schema["enum"]:
        return schema["enum"][0]
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), "string")
    if kind == "integer":
        return 1
    if kind == "number":
        return 1
    if kind == "boolean":
        return True
    if kind == "array":
        return []
    if kind == "object":
        return _sample_args(schema)
    return "test"


def _sample_args(schema: Any) -> dict:
    if not isinstance(schema, dict):
        return {}
    props = schema.get("properties")
    props = props if isinstance(props, dict) else {}
    required = schema.get("required")
    required = required if isinstance(required, list) else []
    return {name: _sample_value(props.get(name)) for name in required if isinstance(name, str)}


def forced_tool(body: dict, prompt: str = "") -> ToolStep | None:
    """The tool a request forces: ``tool_choice`` is ``required`` or names a function, or the
    only tool on offer is named in backticks by ``prompt`` (a tool-calling probe)."""
    choice = body.get("tool_choice")
    tools = body.get("tools")
    if not isinstance(tools, list) or not tools:
        return None
    functions = [t.get("function") for t in tools
                 if isinstance(t, dict) and isinstance(t.get("function"), dict)]
    functions = [f for f in functions if isinstance(f.get("name"), str)]
    if not functions:
        return None
    target = None
    if choice == "required":
        target = functions[0]
    elif isinstance(choice, dict):
        fn = choice.get("function")
        wanted = fn.get("name") if isinstance(fn, dict) else choice.get("name")
        target = next((f for f in functions if f["name"] == wanted), None)
    elif choice != "none" and len(functions) == 1 and "`%s`" % functions[0]["name"] in prompt:
        target = functions[0]
    if target is None:
        return None
    return ToolStep(target["name"], json.dumps(_sample_args(target.get("parameters"))))


def decide(body: dict) -> Turn:
    """Pick the assistant turn for a chat-completions request body."""
    messages = [m for m in body.get("messages", []) if isinstance(m, dict)]
    turn = Turn()
    idx = find_script_index(messages)
    if idx < 0:
        forced = forced_tool(body)
        if forced and not any(m.get("role") == "tool" for m in messages):
            turn.tool_calls = [_new_call(forced.name, forced.arguments)]
        else:
            turn.content = "mock-1 ready."
        return turn

    script_text = text_of(messages[idx].get("content"))
    if script_text.startswith(TEAM_NOTICE):
        script_text = team_script(messages) or script_text
    script = parse_script(script_text)
    after = messages[idx + 1:]
    done_turns = sum(1 for m in after if m.get("role") == "assistant" and m.get("tool_calls"))
    last_result = None
    for m in after:
        if m.get("role") == "tool":
            last_result = text_of(m.get("content"))

    turn.reasoning = script.think
    turn.slow = script.slow
    if script.error_status and not any(m.get("role") in ("assistant", "tool") for m in after):
        turn.error_status = script.error_status
        turn.error_times = script.error_times
        digest = hashlib.sha256(
            json.dumps(messages[:idx + 1], sort_keys=True, default=str).encode("utf-8"))
        turn.error_key = digest.hexdigest()

    if script.problems:
        turn.content = "mock_llm: " + "; ".join(script.problems)
        return turn

    steps = script.steps
    if not steps:
        forced = None if script.has_directive else forced_tool(body, script_text)
        if forced is None and script.say is None:
            forced = forced_tool(body)
        if forced:
            steps = [[forced]]

    if done_turns < len(steps):
        request = newest_request(after)
        if request is not None or not any(REQUEST_PLACE in s.arguments for s in steps[done_turns]):
            turn.tool_calls = [_new_call(s.name, s.arguments.replace(REQUEST_PLACE, request or "")) for s in steps[done_turns]]
            return turn

    if script.say is not None:
        turn.content = script.say
    elif last_result is not None:
        turn.content = "Done. Last tool result: " + last_result[:RESULT_QUOTE_CHARS]
    elif script.has_directive:
        turn.content = script.plain or "ok"
    else:
        turn.content = script_text if script_text.strip() else "(empty message)"
    return turn


# --------------------------------------------------------------------------- wire format

def split_text(text: str, size: int) -> list[str]:
    """Cut text into several pieces (at least two when it has two characters)."""
    if not text:
        return []
    size = max(size, int(math.ceil(len(text) / float(MAX_PIECES))))
    if len(text) <= size and len(text) > 1:
        size = int(math.ceil(len(text) / 2.0))
    return [text[i:i + size] for i in range(0, len(text), size)]


def estimate_usage(body: dict, turn: Turn) -> dict:
    prompt_chars = len(json.dumps(body.get("messages", []), default=str))
    out_chars = len(turn.content) + len(turn.reasoning)
    out_chars += sum(len(c["function"]["name"]) + len(c["function"]["arguments"])
                     for c in turn.tool_calls)
    prompt = max(1, prompt_chars // 4)
    completion = max(1, out_chars // 4)
    return {"prompt_tokens": prompt, "completion_tokens": completion,
            "total_tokens": prompt + completion}


def stream_deltas(turn: Turn) -> list[tuple[dict, str | None]]:
    """The (delta, finish_reason) pairs of a streamed turn, in order."""
    out: list[tuple[dict, str | None]] = [({"role": "assistant", "content": ""}, None)]
    for piece in split_text(turn.reasoning, CONTENT_CHUNK):
        out.append(({"reasoning_content": piece}, None))
    for piece in split_text(turn.content, CONTENT_CHUNK):
        out.append(({"content": piece}, None))
    for index, call in enumerate(turn.tool_calls):
        out.append(({"tool_calls": [{"index": index, "id": call["id"], "type": "function",
                                     "function": {"name": call["function"]["name"],
                                                  "arguments": ""}}]}, None))
        for piece in split_text(call["function"]["arguments"], ARGS_CHUNK):
            out.append(({"tool_calls": [{"index": index,
                                         "function": {"arguments": piece}}]}, None))
    out.append(({}, turn.finish_reason))
    return out


def completion_json(body: dict, turn: Turn, completion_id: str, created: int) -> dict:
    message: dict[str, Any] = {"role": "assistant", "content": turn.content or None}
    if turn.reasoning:
        message["reasoning_content"] = turn.reasoning
    if turn.tool_calls:
        message["tool_calls"] = turn.tool_calls
    return {"id": completion_id, "object": "chat.completion", "created": created,
            "model": body.get("model") or MODEL_ID,
            "choices": [{"index": 0, "message": message, "logprobs": None,
                         "finish_reason": turn.finish_reason}],
            "usage": estimate_usage(body, turn)}


def error_response(status: int, message: str, kind: str = "invalid_request_error") -> web.Response:
    return web.json_response(
        {"error": {"message": message, "type": kind, "param": None, "code": None}}, status=status)


# --------------------------------------------------------------------------- handlers

async def handle_models(request: web.Request) -> web.Response:
    if "anthropic-version" in request.headers:
        denied = check_anthropic_auth(request)
        if denied is not None:
            return denied
        return web.json_response({"data": [
            {"type": "model", "id": MODEL_ID, "display_name": "Mock 1", "created_at": "2023-11-14T22:13:20Z",
             "max_input_tokens": 200000, "max_tokens": 64000}],
            "has_more": False, "first_id": MODEL_ID, "last_id": MODEL_ID})
    denied = check_auth(request)
    if denied is not None:
        return denied
    return web.json_response({"object": "list", "data": [
        {"id": MODEL_ID, "object": "model", "created": 1700000000, "owned_by": "cybertron"}]})


def check_auth(request: web.Request) -> web.Response | None:
    key = request.app[K_API_KEY]
    if key and request.headers.get("Authorization", "") != "Bearer " + key:
        return error_response(401, "Incorrect API key provided.", "authentication_error")
    return None


async def handle_chat(request: web.Request) -> web.StreamResponse:
    app = request.app
    try:
        body = json.loads(await request.read() or b"null")
    except ValueError:
        return error_response(400, "Request body is not valid JSON.")
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
        return error_response(400, "'messages' must be an array.")

    recorded = app[K_REQUESTS]
    recorded.append({"at": time.time(), "path": request.path, "body": body, "images": image_parts(body),
                     "authorization": request.headers.get("Authorization", "")})
    del recorded[:-MAX_RECORDED]

    denied = check_auth(request)
    if denied is not None:
        return denied

    strict = app[K_STRICT]
    if strict.get("max_tokens") and "max_tokens" in body:
        return web.json_response({"error": {
            "message": "Unsupported parameter: 'max_tokens' is not supported with this model. "
                       "Use 'max_completion_tokens' instead.",
            "type": "invalid_request_error", "param": "max_tokens", "code": "unsupported_parameter"}}, status=400)
    if strict.get("temperature") and body.get("temperature") not in (None, 1, 1.0):
        return web.json_response({"error": {
            "message": "Unsupported value: 'temperature' does not support %s with this model. "
                       "Only the default (1) value is supported." % body["temperature"],
            "type": "invalid_request_error", "param": "temperature", "code": "unsupported_value"}}, status=400)

    turn = decide(body)

    if turn.error_status:
        counts = app[K_ERRORS]
        seen = counts.get(turn.error_key, 0)
        if seen < turn.error_times:
            counts[turn.error_key] = seen + 1
            kind = "rate_limit_error" if turn.error_status == 429 else "server_error"
            return error_response(
                turn.error_status,
                "mock_llm scripted failure %d of %d" % (seen + 1, turn.error_times), kind)

    completion_id = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())

    if not body.get("stream"):
        if turn.slow:
            await asyncio.sleep(turn.slow)
        return web.json_response(completion_json(body, turn, completion_id, created))

    return await stream_turn(request, body, turn, completion_id, created)


async def stream_turn(request: web.Request, body: dict, turn: Turn,
                      completion_id: str, created: int) -> web.StreamResponse:
    model = body.get("model") or MODEL_ID
    response = web.StreamResponse(status=200, headers={
        "Content-Type": "text/event-stream; charset=utf-8",
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    })
    await response.prepare(request)

    async def send(payload: Any) -> None:
        data = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        await response.write(("data: " + data + "\n\n").encode("utf-8"))

    deltas = stream_deltas(turn)
    pause = turn.slow / len(deltas) if turn.slow else 0.0
    stream_options = body.get("stream_options")
    want_usage = isinstance(stream_options, dict) and bool(stream_options.get("include_usage"))
    try:
        for delta, finish in deltas:
            if pause:
                await asyncio.sleep(pause)
            chunk = {"id": completion_id, "object": "chat.completion.chunk", "created": created,
                     "model": model,
                     "choices": [{"index": 0, "delta": delta, "logprobs": None,
                                  "finish_reason": finish}]}
            if want_usage:
                chunk["usage"] = None
            await send(chunk)
        if want_usage:
            await send({"id": completion_id, "object": "chat.completion.chunk",
                        "created": created, "model": model, "choices": [],
                        "usage": estimate_usage(body, turn)})
        await send("[DONE]")
        await response.write_eof()
    except (ConnectionError, RuntimeError):
        pass        # the client went away mid-stream (a stop test); nothing to clean up
    return response


# --------------------------------------------------------------------------- Anthropic mode

def anthropic_error(status: int, message: str, kind: str | None = None) -> web.Response:
    kinds = {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error",
             404: "not_found_error", 413: "request_too_large", 429: "rate_limit_error",
             500: "api_error", 504: "timeout_error", 529: "overloaded_error"}
    return web.json_response({"type": "error", "request_id": "req_mock",
                              "error": {"type": kind or kinds.get(status, "api_error"), "message": message}},
                             status=status)


def check_anthropic_auth(request: web.Request) -> web.Response | None:
    key = request.headers.get("x-api-key", "")
    wanted = request.app[K_API_KEY]
    if not key or (wanted and key != wanted):
        return anthropic_error(401, "invalid x-api-key")
    if not request.headers.get("anthropic-version", "").strip():
        return anthropic_error(400, "anthropic-version: header is required")
    return None


def _blocks(content: Any) -> list[dict]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def validate_messages_body(body: dict, version: str) -> str | None:
    """The reason the real API would answer 400, or None."""
    for key in body:
        if key not in ANTHROPIC_FIELDS:
            return "%s: Extra inputs are not permitted" % key
    if not isinstance(body.get("model"), str) or not body["model"]:
        return "model: Field required"
    limit = body.get("max_tokens")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        return "max_tokens: Field required"
    if limit > ANTHROPIC_MAX_TOKENS:
        return ("max_tokens: %d > %d, which is the maximum allowed number of output tokens for %s"
                % (limit, ANTHROPIC_MAX_TOKENS, body["model"]))
    if version >= ANTHROPIC_NO_SAMPLING_FROM:
        for key in ("temperature", "top_p", "top_k"):
            if key in body:
                return "%s: this parameter is not supported on API version %s" % (key, version)
    system = body.get("system")
    if system is not None and not isinstance(system, str):
        if not isinstance(system, list) or not all(
                isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str) and b["text"].strip()
                for b in system):
            return "system: Input should be a string or a list of non-empty text blocks"
    tool_names: set[str] = set()
    for index, tool in enumerate(body.get("tools") or []):
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not isinstance(
                tool.get("input_schema"), dict) or tool["input_schema"].get("type") != "object":
            return "tools.%d: a tool needs a name and an input_schema of type object" % index
        name = tool["name"]
        if not 1 <= len(name) <= 64 or any(c not in ANTHROPIC_TOOL_NAME for c in name):
            return "tools.%d.custom.name: String should match pattern '^[a-zA-Z0-9_-]{1,64}$'" % index
        if name in tool_names:
            return "tools: Tool names must be unique."
        tool_names.add(name)
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return "messages: at least one message is required"
    open_ids: list[str] = []
    used_ids: set[str] = set()          # tool_use ids are unique in the whole conversation
    for index, msg in enumerate(messages):
        role = msg.get("role") if isinstance(msg, dict) else None
        if role not in ("user", "assistant"):
            return "messages.%d.role: Input should be 'user' or 'assistant'" % index
        if role != ("user" if index % 2 == 0 else "assistant"):
            return 'messages: roles must alternate between "user" and "assistant"' if index else \
                "messages: first message must use the \"user\" role"
        content = msg.get("content")
        if isinstance(content, str):
            if not content.strip():
                return "messages.%d: text content blocks must be non-empty" % index
        elif not isinstance(content, list) or not content:
            return "messages.%d.content: Input should be a string or a non-empty list of blocks" % index
        blocks = _blocks(content)
        results: list[str] = []
        body_started = False
        for at, block in enumerate(blocks):
            kind = block.get("type")
            where = "messages.%d.content.%d" % (index, at)
            if kind == "text":
                if not isinstance(block.get("text"), str) or not block["text"].strip():
                    return where + ": text content blocks must contain non-whitespace text"
            elif kind == "image":
                source = block.get("source")
                if role != "user" or not isinstance(source, dict) or source.get("type") not in ("base64", "url"):
                    return where + ": invalid image block"
                if source["type"] == "base64" and (source.get("media_type") not in (
                        "image/jpeg", "image/png", "image/gif", "image/webp") or not source.get("data")):
                    return where + ".source: invalid base64 image"
            elif kind == "tool_use":
                if role != "assistant" or not isinstance(block.get("input"), dict) or not block.get("name") \
                        or not isinstance(block.get("id"), str) \
                        or not block["id"] or any(not (c.isalnum() or c in "_-") for c in block["id"]):
                    return where + ": invalid tool_use block"
                if block["id"] in used_ids:
                    return where + ": `tool_use` ids must be unique"
                used_ids.add(block["id"])
            elif kind == "tool_result":
                if role != "user" or body_started:
                    return where + ": tool_result blocks must come first in a user message"
                if block.get("tool_use_id") not in open_ids or block.get("tool_use_id") in results:
                    return where + ": unexpected tool_use_id found in tool_result blocks: %s" % block.get("tool_use_id")
                results.append(block["tool_use_id"])
            elif kind in ("thinking", "redacted_thinking"):
                if role != "assistant":
                    return where + ": thinking blocks belong to assistant messages"
            else:
                return where + ": unknown content block type %r" % kind
            if kind != "tool_result":
                body_started = True
        if role == "user" and sorted(results) != sorted(open_ids):
            return ("messages.%d: tool_use ids were found without tool_result blocks immediately after: %s"
                    % (index - 1, ", ".join(i for i in open_ids if i not in results)))
        open_ids = [b["id"] for b in blocks if b.get("type") == "tool_use"] if role == "assistant" else []
    if messages[-1].get("role") == "assistant":
        return "This model does not support assistant message prefill. The conversation must end with a user message."
    return None


def anthropic_to_chat(body: dict) -> dict:
    """A Messages request as the chat-completions body ``decide()`` understands."""
    out: list[dict] = []
    for msg in body.get("messages") or []:
        blocks = _blocks(msg.get("content"))
        if msg.get("role") == "assistant":
            calls = [{"id": b.get("id"), "type": "function",
                      "function": {"name": b.get("name"), "arguments": json.dumps(b.get("input") or {})}}
                     for b in blocks if b.get("type") == "tool_use"]
            item: dict[str, Any] = {"role": "assistant", "content": text_of(blocks)}
            if calls:
                item["tool_calls"] = calls
            out.append(item)
            continue
        for block in blocks:
            if block.get("type") == "tool_result":
                out.append({"role": "tool", "tool_call_id": block.get("tool_use_id"),
                            "content": text_of(block.get("content"))})
        rest = [b for b in blocks if b.get("type") != "tool_result"]
        if rest:
            out.append({"role": "user", "content": rest})
    chat: dict[str, Any] = {"messages": out, "tools": [
        {"type": "function", "function": {"name": t.get("name"), "parameters": t.get("input_schema")}}
        for t in body.get("tools") or [] if isinstance(t, dict)]}
    choice = body.get("tool_choice")
    if isinstance(choice, dict):
        kind = choice.get("type")
        chat["tool_choice"] = {"any": "required", "none": "none"}.get(kind, {"name": choice.get("name")}
                                                                      if kind == "tool" else None)
    return chat


def anthropic_content(turn: Turn) -> list[dict]:
    """The content blocks of a turn; ``_raw`` holds the verbatim argument text for streaming."""
    blocks: list[dict] = []
    if turn.reasoning:
        blocks.append({"type": "thinking", "thinking": turn.reasoning, "signature": "sig_mock"})
    if turn.content:
        blocks.append({"type": "text", "text": turn.content})
    for call in turn.tool_calls:
        raw = call["function"]["arguments"]
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        blocks.append({"type": "tool_use", "id": "toolu_" + call["id"][5:], "name": call["function"]["name"],
                       "input": parsed if isinstance(parsed, dict) else {}, "_raw": raw})
    return blocks


def anthropic_usage(body: dict, turn: Turn) -> dict:
    usage = estimate_usage({"messages": [body.get("system"), body.get("messages")]}, turn)
    return {"input_tokens": usage["prompt_tokens"], "output_tokens": usage["completion_tokens"],
            "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}


def anthropic_events(body: dict, turn: Turn, message_id: str) -> list[dict]:
    usage = anthropic_usage(body, turn)
    stop = "tool_use" if turn.tool_calls else "end_turn"
    events: list[dict] = [{"type": "message_start", "message": {
        "id": message_id, "type": "message", "role": "assistant", "model": body.get("model") or MODEL_ID,
        "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": dict(usage, output_tokens=1)}}, {"type": "ping"}]
    for index, block in enumerate(anthropic_content(turn)):
        kind = block["type"]
        if kind == "thinking":
            start = {"type": "thinking", "thinking": "", "signature": ""}
            deltas = [{"type": "thinking_delta", "thinking": p} for p in split_text(block["thinking"], CONTENT_CHUNK)]
            deltas.append({"type": "signature_delta", "signature": block["signature"]})
        elif kind == "text":
            start = {"type": "text", "text": ""}
            deltas = [{"type": "text_delta", "text": p} for p in split_text(block["text"], CONTENT_CHUNK)]
        else:
            start = {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}
            deltas = [{"type": "input_json_delta", "partial_json": p} for p in split_text(block["_raw"], ARGS_CHUNK)]
        events.append({"type": "content_block_start", "index": index, "content_block": start})
        events += [{"type": "content_block_delta", "index": index, "delta": d} for d in deltas]
        events.append({"type": "content_block_stop", "index": index})
    events.append({"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                   "usage": {"output_tokens": usage["output_tokens"]}})
    events.append({"type": "message_stop"})
    return events


async def handle_messages(request: web.Request) -> web.StreamResponse:
    app = request.app
    try:
        body = json.loads(await request.read() or b"null")
    except ValueError:
        return anthropic_error(400, "The request body is not valid JSON.")
    if not isinstance(body, dict):
        return anthropic_error(400, "The request body must be a JSON object.")
    version = request.headers.get("anthropic-version", "").strip()
    recorded = app[K_REQUESTS]
    recorded.append({"at": time.time(), "path": request.path, "body": body, "images": image_parts(body),
                     "authorization": request.headers.get("Authorization", ""),
                     "x_api_key": request.headers.get("x-api-key", ""), "anthropic_version": version})
    del recorded[:-MAX_RECORDED]

    denied = check_anthropic_auth(request)
    if denied is not None:
        return denied
    problem = validate_messages_body(body, version)
    if problem:
        return anthropic_error(400, problem)

    turn = decide(anthropic_to_chat(body))
    if turn.error_status:
        counts = app[K_ERRORS]
        seen = counts.get(turn.error_key, 0)
        if seen < turn.error_times:
            counts[turn.error_key] = seen + 1
            return anthropic_error(turn.error_status,
                                   "mock_llm scripted failure %d of %d" % (seen + 1, turn.error_times))

    message_id = "msg_" + uuid.uuid4().hex[:24]
    if not body.get("stream"):
        if turn.slow:
            await asyncio.sleep(turn.slow)
        content = [{k: v for k, v in b.items() if k != "_raw"} for b in anthropic_content(turn)]
        return web.json_response({
            "id": message_id, "type": "message", "role": "assistant", "model": body.get("model") or MODEL_ID,
            "content": content, "stop_reason": "tool_use" if turn.tool_calls else "end_turn",
            "stop_sequence": None, "usage": anthropic_usage(body, turn)})

    response = web.StreamResponse(status=200, headers={
        "Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-cache"})
    await response.prepare(request)
    events = anthropic_events(body, turn, message_id)
    pause = turn.slow / len(events) if turn.slow else 0.0
    try:
        for event in events:
            if pause:
                await asyncio.sleep(pause)
            await response.write(("event: %s\ndata: %s\n\n" % (
                event["type"], json.dumps(event, ensure_ascii=False))).encode("utf-8"))
        await response.write_eof()
    except (ConnectionError, RuntimeError):
        pass        # the client went away mid-stream
    return response


async def handle_transcription(request: web.Request) -> web.Response:
    denied = check_auth(request)
    if denied is not None:
        return denied
    try:
        form = await request.post()
    except ValueError:
        return error_response(400, "Expected multipart/form-data.")
    upload = form.get("file")
    if not hasattr(upload, "file") or not form.get("model"):
        return error_response(400, "file and model are required.")
    size = len(upload.file.read())
    if not size:
        return error_response(400, "The audio file is empty.")
    return web.json_response({"text": "mock transcription of %d bytes" % size})


async def handle_recorded(request: web.Request) -> web.Response:
    return web.json_response({"requests": request.app[K_REQUESTS]})


async def handle_reset(request: web.Request) -> web.Response:
    request.app[K_REQUESTS].clear()
    request.app[K_ERRORS].clear()
    return web.json_response({"ok": True})


async def handle_root(request: web.Request) -> web.Response:
    return web.json_response({"service": "cybertron mock_llm", "models": [MODEL_ID]})


def create_app(api_key: str = "", reject_max_tokens: bool = False,
               reject_temperature: bool = False) -> web.Application:
    """Build the aiohttp application. ``api_key`` (optional) makes Bearer auth mandatory (and
    is the only accepted ``x-api-key``). ``reject_*``: behave like newer OpenAI models."""
    app = web.Application(client_max_size=64 * 1024 * 1024)
    app[K_REQUESTS] = []
    app[K_ERRORS] = {}
    app[K_API_KEY] = api_key or ""
    app[K_STRICT] = {"max_tokens": bool(reject_max_tokens), "temperature": bool(reject_temperature)}
    for prefix in ("/v1", ""):
        app.router.add_get(prefix + "/models", handle_models)
        app.router.add_post(prefix + "/chat/completions", handle_chat)
        app.router.add_post(prefix + "/messages", handle_messages)
        app.router.add_post(prefix + "/audio/transcriptions", handle_transcription)
    app.router.add_get("/", handle_root)
    app.router.add_get("/_mock/requests", handle_recorded)
    app.router.add_post("/_mock/reset", handle_reset)
    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scripted OpenAI-compatible fake LLM.")
    parser.add_argument("--host", default="127.0.0.1",
                        help="bind address (default 127.0.0.1; use 0.0.0.0 to serve a VM)")
    parser.add_argument("--port", type=int, default=8099)
    parser.add_argument("--api-key", default="",
                        help="require 'Authorization: Bearer <key>' on every request")
    parser.add_argument("--reject-max-tokens", action="store_true",
                        help="chat/completions answers 400 to 'max_tokens' (wants max_completion_tokens)")
    parser.add_argument("--reject-temperature", action="store_true",
                        help="chat/completions answers 400 to a temperature other than 1")
    args = parser.parse_args(argv)
    print("mock_llm listening on http://%s:%d/v1 (model %s; OpenAI chat/completions + Anthropic messages)"
          % (args.host, args.port, MODEL_ID), flush=True)
    web.run_app(create_app(args.api_key, args.reject_max_tokens, args.reject_temperature),
                host=args.host, port=args.port, print=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
