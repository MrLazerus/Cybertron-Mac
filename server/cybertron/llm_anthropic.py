"""Anthropic Messages API wire format for :mod:`cybertron.llm` (provider ``protocol == "anthropic"``).

The rest of Cybertron speaks one internal dialect: OpenAI-shaped ``messages`` / ``tools`` going in
and an :class:`~cybertron.llm.LLMResult` coming out. This module is the translation layer for
``POST {root}/v1/messages`` (raw HTTP, no SDK):

* :func:`build_body` / :func:`convert_messages` / :func:`convert_tools` turn a request into the
  Messages shape: the system prompt becomes the top-level ``system`` field, images become
  ``image`` blocks, assistant ``tool_calls`` become ``tool_use`` blocks, ``tool`` messages become
  ``tool_result`` blocks grouped into ONE user message right after the assistant turn, and
  consecutive messages of one role are merged (the API wants strict alternation);
* :class:`MessageAccumulator` folds the streamed events (``message_start``,
  ``content_block_start`` / ``_delta`` / ``_stop``, ``message_delta``, ``message_stop``, ``ping``,
  ``error``) or one whole JSON message back into an ``LLMResult``.

Decisions worth knowing (see SPEC "Deviations"):

* ``anthropic-version`` is ``2026-10-21`` unless the provider's custom headers set another one.
  That version rejects ``temperature`` / ``top_p`` / ``top_k`` on every model, so the provider's
  temperature is only sent when an older version is configured.
* ``thinking`` blocks are shown (``thinking_delta`` feeds the reasoning channel) but never sent
  back. A thinking block's signature binds it to the exact conversation prefix that produced it,
  and Cybertron edits history (compaction, trimming, a system prompt rebuilt per run), which would
  make replayed blocks fail with a 400. Leaving *all* of them out is always accepted. For the
  same reason no ``thinking`` parameter is sent by default: models that think on their own still
  do, and anything else can be asked for through the provider's ``extra_body``.
* One prompt-cache breakpoint is put on the system prompt (covers tools + system, which are
  stable for a whole run). ``extra_body: {"cache_control": false}`` turns it off.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from typing import Any, Callable, Optional

from .llm import FINISH_CONTEXT, LLMError, LLMResult, _error_text, _text_of, merge_body

log = logging.getLogger("cybertron.llm")

DEFAULT_BASE_URL = "https://api.anthropic.com"
API_VERSION = "2026-10-21"
SAMPLING_REMOVED_IN = "2026-10-21"      # from this version on, sampling parameters are a 400
SAMPLING_FIELDS = ("temperature", "top_p", "top_k")
# ``max_tokens`` is required. Used only when neither the caller nor the provider row has a limit.
DEFAULT_MAX_TOKENS_STREAM = 64000
DEFAULT_MAX_TOKENS = 16000

IMAGE_TYPES = ("image/jpeg", "image/png", "image/gif", "image/webp")
MISSING_RESULT = "No result was recorded for this tool call."
CONTINUE_TEXT = "Continue."

# stop_reason -> the OpenAI-style finish_reason the runtime understands.
_FINISH = {
    "end_turn": "stop", "stop_sequence": "stop", "pause_turn": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "length",
    # Not an output limit: prompt + output filled the model's window. The runtime condenses the
    # conversation instead of telling the user to raise max output tokens.
    "model_context_window_exceeded": FINISH_CONTEXT,
}
_RETRYABLE_ERRORS = ("overloaded_error", "api_error", "rate_limit_error", "timeout_error")
_ID_BAD = re.compile(r"[^a-zA-Z0-9_-]")
_DATA_URL = re.compile(r"^data:([^;,]+)((?:;[^;,]+)*?)(;base64)?,(.*)$", re.DOTALL | re.IGNORECASE)


# ---------------------------------------------------------------------------------------------
# endpoint and headers
# ---------------------------------------------------------------------------------------------

def root_url(base_url: str) -> str:
    """``https://api.anthropic.com`` however it was typed: empty, with ``/``, with ``/v1``."""
    url = (base_url or "").strip().rstrip("/")
    if url.lower().endswith("/v1"):
        url = url[:-3].rstrip("/")
    return url or DEFAULT_BASE_URL


def _custom(headers: dict, name: str) -> str | None:
    for key, value in (headers or {}).items():
        if str(key).lower() == name:
            return str(value)
    return None


def api_version(headers: dict) -> str:
    return (_custom(headers, "anthropic-version") or API_VERSION).strip()


def request_headers(api_key: str, custom: dict, stream: bool) -> dict:
    """``x-api-key`` + ``anthropic-version``; the provider's own headers win (a gateway that wants
    ``Authorization: Bearer`` or another API version is configured that way)."""
    headers = {"Content-Type": "application/json",
               "Accept": "text/event-stream, application/json" if stream else "application/json"}
    if _custom(custom, "anthropic-version") is None:
        headers["anthropic-version"] = API_VERSION
    if api_key and _custom(custom, "x-api-key") is None and _custom(custom, "authorization") is None:
        headers["x-api-key"] = api_key
    headers.update(custom or {})
    return headers


# ---------------------------------------------------------------------------------------------
# request translation
# ---------------------------------------------------------------------------------------------

def _tool_id(value: Any) -> str:
    """Tool ids must match ``[a-zA-Z0-9_-]+``; history may hold ids minted by another provider."""
    return _ID_BAD.sub("_", str(value or "")) or "toolu_unknown"


def _text_block(text: str) -> dict:
    return {"type": "text", "text": text}


def _image_block(url: Any) -> dict:
    if isinstance(url, dict):
        url = url.get("url")
    url = str(url or "").strip()
    match = _DATA_URL.match(url)
    if match:
        media, data = match.group(1).lower(), match.group(4).strip()
        if media == "image/jpg":
            media = "image/jpeg"
        if media in IMAGE_TYPES and match.group(3) and data:
            return {"type": "image", "source": {"type": "base64", "media_type": media, "data": data}}
        return _text_block("[image omitted: unsupported format %s]" % media)
    if url.lower().startswith(("http://", "https://")):
        return {"type": "image", "source": {"type": "url", "url": url}}
    return _text_block("[image omitted: unreadable source]")


def _content_blocks(content: Any) -> list[dict]:
    """OpenAI message content (string, parts list, None) -> text / image blocks. Empty and
    whitespace-only text is dropped: the API rejects such blocks."""
    if content is None:
        return []
    if isinstance(content, str):
        return [_text_block(content)] if content.strip() else []
    if not isinstance(content, list):
        text = str(content)
        return [_text_block(text)] if text.strip() else []
    out: list[dict] = []
    for part in content:
        if isinstance(part, str):
            if part.strip():
                out.append(_text_block(part))
            continue
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind in ("text", "input_text"):
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                out.append(_text_block(text))
        elif kind == "image_url":
            out.append(_image_block(part.get("image_url")))
        elif kind == "input_image":
            out.append(_image_block(part.get("image_url") or part.get("url")))
        elif kind == "image" and isinstance(part.get("source"), dict):
            out.append({"type": "image", "source": part["source"]})     # already in Messages form
    return out


def _tool_input(arguments: Any) -> dict:
    if isinstance(arguments, dict):
        return arguments
    try:
        parsed = json.loads(arguments) if isinstance(arguments, str) and arguments.strip() else {}
    except ValueError:
        parsed = {}
    return parsed if isinstance(parsed, dict) else {}


def _tool_result(msg: dict) -> dict:
    block: dict[str, Any] = {"type": "tool_result", "tool_use_id": _tool_id(msg.get("tool_call_id"))}
    content = msg.get("content")
    if isinstance(content, list):
        blocks = _content_blocks(content)
        if blocks:
            block["content"] = blocks
    else:
        text = "" if content is None else str(content)
        if text.strip():
            block["content"] = text
    return block


def _result_text(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def convert_messages(messages: list[dict]) -> tuple[str, list[dict]]:
    """Internal (OpenAI-shaped) messages -> ``(system, messages)`` for the Messages API.

    Guarantees of the result: roles alternate starting with ``user`` and ending with ``user``;
    every ``tool_use`` is answered by a ``tool_result`` in the very next message, results first;
    no empty text blocks. Thinking is never sent back (module docstring).
    """
    system: list[str] = []
    out: list[dict] = []
    started = False

    def push(role: str, blocks: list[dict]) -> None:
        if not blocks:
            return
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": list(blocks)})

    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role in ("system", "developer"):
            text = _text_of(msg.get("content"))
            if not text.strip():
                continue
            if not started:
                system.append(text)
            else:
                # An instruction in the middle of the conversation. ``role: system`` inside
                # ``messages`` is not accepted by every model, a marked user block always is.
                push("user", [_text_block("<system-reminder>\n%s\n</system-reminder>" % text)])
            continue
        started = True
        if role == "user":
            push("user", _content_blocks(msg.get("content")))
        elif role == "assistant":
            blocks = _content_blocks(msg.get("content"))
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") if isinstance(call, dict) and isinstance(call.get("function"), dict) else {}
                name = str(fn.get("name") or "").strip()
                if not name:
                    continue
                blocks.append({"type": "tool_use", "id": _tool_id(call.get("id")), "name": name,
                               "input": _tool_input(fn.get("arguments"))})
            push("assistant", blocks)
        elif role in ("tool", "function"):
            push("user", [_tool_result(msg)])

    out = _pair_tool_results(out)
    if not out or out[0]["role"] != "user":
        out.insert(0, {"role": "user", "content": [_text_block("(The conversation so far follows.)")]})
    if out[-1]["role"] == "assistant":
        # A trailing assistant message would be a prefill, which current models reject.
        out.append({"role": "user", "content": [_text_block(CONTINUE_TEXT)]})
    return "\n\n".join(system), out


def _pair_tool_results(messages: list[dict]) -> list[dict]:
    """Make tool_use / tool_result line up the way the API insists on.

    A call without a result gets a synthetic error result; a result without a call directly
    before it (its call was compacted away, or it is a duplicate) is kept as plain text.
    tool_use ids are made unique across the WHOLE conversation (history written by an
    OpenAI-compatible server may reuse ``call_0`` in every turn); a renamed call takes its
    result along.
    """
    out: list[dict] = []
    open_ids: list[str] = []            # tool_use ids of the assistant message just before
    waiting: dict[str, list[str]] = {}  # id as history has it -> ids those calls carry now
    seen: set[str] = set()
    taken = {b["id"] for m in messages if m["role"] == "assistant"
             for b in m["content"] if b.get("type") == "tool_use"}
    for msg in messages:
        if msg["role"] == "assistant":
            if open_ids:                # cannot happen after merging, but never leave calls open
                out.append({"role": "user", "content": [_missing(i) for i in open_ids]})
            waiting = {}
            for block in msg["content"]:
                if block.get("type") == "tool_use":
                    base, n = block["id"], 1
                    # A made-up id must not be one that another call has by itself either.
                    while block["id"] in seen or (n > 1 and block["id"] in taken):
                        n += 1
                        block["id"] = "%s_%d" % (base, n)
                    seen.add(block["id"])
                    waiting.setdefault(base, []).append(block["id"])
            open_ids = [b["id"] for b in msg["content"] if b.get("type") == "tool_use"]
            out.append(msg)
            continue
        results: list[dict] = []
        rest: list[dict] = []
        for block in msg["content"]:
            if block.get("type") != "tool_result":
                rest.append(block)
            elif waiting.get(block["tool_use_id"]):
                block["tool_use_id"] = waiting[block["tool_use_id"]].pop(0)
                results.append(block)
            else:
                text = _result_text(block)
                rest.append(_text_block("[Result of an earlier tool call]\n" + text if text.strip()
                                        else "[Result of an earlier tool call: no output]"))
                rest.extend(b for b in (block.get("content") if isinstance(block.get("content"), list) else [])
                            if isinstance(b, dict) and b.get("type") == "image")
        answered = {b["tool_use_id"] for b in results}
        results.sort(key=lambda b: open_ids.index(b["tool_use_id"]))
        results += [_missing(i) for i in open_ids if i not in answered]
        open_ids, waiting = [], {}
        out.append({"role": "user", "content": results + rest})
    if open_ids:
        out.append({"role": "user", "content": [_missing(i) for i in open_ids]})
    return out


def _missing(tool_use_id: str) -> dict:
    return {"type": "tool_result", "tool_use_id": tool_use_id, "content": MISSING_RESULT, "is_error": True}


def convert_tools(tools: list[dict] | None) -> list[dict]:
    """OpenAI function tools -> ``{"name", "description", "input_schema"}``."""
    out: list[dict] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else None
        if fn is None:
            if isinstance(tool.get("name"), str) and isinstance(tool.get("input_schema"), dict):
                out.append(tool)                        # already in Messages form
            continue
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        schema = fn.get("parameters")
        if not isinstance(schema, dict) or schema.get("type") != "object":
            schema = {"type": "object", "properties": {}}
        item: dict[str, Any] = {"name": name, "input_schema": schema}
        if fn.get("description"):
            item["description"] = str(fn["description"])
        out.append(item)
    return out


def build_body(*, model: str, messages: list[dict], tools: list[dict] | None, stream: bool,
               max_tokens: int | None, temperature: float | None, extra_body: dict | None,
               version: str = API_VERSION, send_temperature: bool = True) -> dict:
    system, converted = convert_messages(messages)
    extra = dict(extra_body or {})
    extra.pop("system", None)                           # the conversation is not overridable
    cache = extra.get("cache_control", True) is not False
    if extra.get("cache_control") is False:
        del extra["cache_control"]
    body: dict[str, Any] = {
        "model": model,
        "max_tokens": int(max_tokens or (DEFAULT_MAX_TOKENS_STREAM if stream else DEFAULT_MAX_TOKENS)),
        "messages": converted,
        "stream": stream,
    }
    if system:
        block = _text_block(system)
        if cache:
            block["cache_control"] = {"type": "ephemeral"}
        body["system"] = [block]
    converted_tools = convert_tools(tools)
    if converted_tools:
        body["tools"] = converted_tools
    if temperature is not None and send_temperature and version < SAMPLING_REMOVED_IN:
        body["temperature"] = max(0.0, min(float(temperature), 1.0))
    body = merge_body(body, extra)
    if version >= SAMPLING_REMOVED_IN:
        # A 400 on every model, also when the value comes from extra_body (kept from the time the
        # provider row spoke another protocol or an older version). Not left to the server's wording.
        for key in SAMPLING_FIELDS:
            body.pop(key, None)
    if not send_temperature:
        body.pop("temperature", None)
    return body


# ---------------------------------------------------------------------------------------------
# response translation
# ---------------------------------------------------------------------------------------------

DeltaCallback = Callable[[str, str], None]


class MessageAccumulator:
    """Folds Messages stream events (or one whole message) into an LLMResult.

    Same surface as the chat-completions accumulator in llm.py: ``chunk(obj)``, ``result()``,
    ``emitted``, ``saw_chunk`` — plus ``done`` once ``message_stop`` arrived.
    """

    def __init__(self, on_delta: Optional[DeltaCallback]):
        self.on_delta = on_delta
        self.content: list[str] = []
        self.reasoning: list[str] = []
        self.blocks: dict[Any, dict] = {}       # stream index -> block being built
        self.order: list[dict] = []
        self.stop_reason: str | None = None
        self.stop_details: Any = None
        self.raw_usage: dict = {}
        self.model = ""
        self.emitted = False
        self.saw_chunk = False
        self.done = False
        self.whole = False              # one complete JSON message, not a stream

    def _emit(self, kind: str, text: str) -> None:
        if not text:
            return
        (self.content if kind == "content" else self.reasoning).append(text)
        self.emitted = True
        if self.on_delta is not None:
            try:
                self.on_delta(kind, text)
            except Exception:       # a UI callback must never break the model stream
                log.exception("on_delta callback failed")

    def _usage(self, raw: Any) -> None:
        if not isinstance(raw, dict):
            return
        for key in ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
            try:
                if raw.get(key) is not None:
                    self.raw_usage[key] = int(raw[key])
            except (TypeError, ValueError):
                pass

    # -- events ---------------------------------------------------------------------------------
    def chunk(self, obj: Any) -> None:
        if not isinstance(obj, dict):
            return
        kind = obj.get("type")
        if kind == "error" or (kind is None and obj.get("error")):
            err = obj.get("error") if isinstance(obj.get("error"), dict) else {}
            raise LLMError("Model endpoint error: " + _error_text(obj, "unknown error"),
                           body=json.dumps(obj)[:2000], retryable=err.get("type") in _RETRYABLE_ERRORS)
        if kind == "message":
            self._whole(obj)
        elif kind == "message_start":
            self.saw_chunk = True
            message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            if message.get("model"):
                self.model = str(message["model"])
            self._usage(message.get("usage"))
        elif kind == "content_block_start":
            self.saw_chunk = True
            self._start(obj.get("index"), obj.get("content_block"))
        elif kind == "content_block_delta":
            self._delta(obj.get("index"), obj.get("delta"))
        elif kind == "message_delta":
            self.saw_chunk = True
            delta = obj.get("delta") if isinstance(obj.get("delta"), dict) else {}
            if delta.get("stop_reason"):
                self.stop_reason = str(delta["stop_reason"])
            if delta.get("stop_details") is not None:
                self.stop_details = delta["stop_details"]
            self._usage(obj.get("usage"))
        elif kind == "message_stop":
            self.done = True
        # ping, content_block_stop and event types added later: nothing to do

    def _start(self, index: Any, raw: Any) -> dict:
        raw = raw if isinstance(raw, dict) else {}
        block = {"type": raw.get("type") or "text", "id": "", "name": "", "json": "", "input": None,
                 "fresh": True}
        self.blocks[index] = block
        self.order.append(block)
        if block["type"] == "tool_use":
            block["id"] = str(raw.get("id") or "")
            block["name"] = str(raw.get("name") or "")
            if isinstance(raw.get("input"), dict) and raw["input"]:
                block["input"] = raw["input"]
        elif block["type"] == "text":
            self._text(block, "content", raw.get("text"))
        elif block["type"] == "thinking":
            self._text(block, "reasoning", raw.get("thinking"))
        return block

    def _text(self, block: dict, kind: str, text: Any) -> None:
        if not isinstance(text, str) or not text:
            return
        if kind == "reasoning" and block.get("fresh") and self.reasoning:
            self._emit("reasoning", "\n\n")         # a second thinking block starts a paragraph
        block["fresh"] = False
        self._emit(kind, text)

    def _delta(self, index: Any, delta: Any) -> None:
        if not isinstance(delta, dict):
            return
        block = self.blocks.get(index)
        kind = delta.get("type")
        if block is None:               # a server that skipped content_block_start
            block = self._start(index, {"type": {"thinking_delta": "thinking", "signature_delta": "thinking",
                                                 "input_json_delta": "tool_use"}.get(kind, "text")})
        if kind == "text_delta":
            self._text(block, "content", delta.get("text"))
        elif kind == "thinking_delta":
            self._text(block, "reasoning", delta.get("thinking"))
        elif kind == "input_json_delta":
            if isinstance(delta.get("partial_json"), str):
                block["json"] += delta["partial_json"]
        # signature_delta, citations_delta: not needed (thinking is never replayed)

    def _whole(self, message: dict) -> None:
        """A complete (non-streamed) message."""
        self.saw_chunk = True
        if message.get("model"):
            self.model = str(message["model"])
        for index, raw in enumerate(message.get("content") if isinstance(message.get("content"), list) else []):
            self._start(index, raw)
        if message.get("stop_reason"):
            self.stop_reason = str(message["stop_reason"])
        self.stop_details = message.get("stop_details")
        self._usage(message.get("usage"))
        self.done = self.whole = True

    # -- result ---------------------------------------------------------------------------------
    def result(self) -> LLMResult:
        if self.stop_reason == "refusal":
            details = self.stop_details if isinstance(self.stop_details, dict) else {}
            why = " ".join(str(x) for x in (details.get("category"), details.get("explanation")) if x)
            raise LLMError("The model declined this request (stop reason: refusal%s)."
                           % (": " + why if why else ""), body=json.dumps({"stop_details": details})[:2000])
        if self.stop_reason is None and not self.done:
            # A stream always ends with message_delta (stop_reason) and message_stop. Without
            # either, the body ended early (a proxy closed it cleanly, a server gave up): what
            # arrived is half a reply, not a finished one, and a half tool call must not run.
            raise LLMError("The model stream ended before the reply was complete (no stop reason was sent).",
                           retryable=True)
        calls = []
        for block in self.order:
            if block["type"] != "tool_use" or not block["name"]:
                continue
            arguments = block["json"]
            if not arguments.strip():
                arguments = json.dumps(block["input"], ensure_ascii=False) if block["input"] else "{}"
            calls.append({"id": block["id"] or "toolu_" + uuid.uuid4().hex[:20], "name": block["name"].strip(),
                          "arguments": arguments})
        finish = _FINISH.get(self.stop_reason or "", self.stop_reason or ("tool_calls" if calls else "stop"))
        usage: dict = {}
        raw = self.raw_usage
        if raw:
            cached = raw.get("cache_creation_input_tokens", 0) + raw.get("cache_read_input_tokens", 0)
            if "input_tokens" in raw or cached:
                # input_tokens is only the uncached remainder; the prompt is the sum of all three.
                usage["prompt_tokens"] = raw.get("input_tokens", 0) + cached
            if "output_tokens" in raw:
                usage["completion_tokens"] = raw["output_tokens"]
            for key in ("cache_creation_input_tokens", "cache_read_input_tokens"):
                if key in raw:
                    usage[key] = raw[key]
        # reasoning_native stays False: it makes the runtime store the reasoning in history to
        # echo it back as ``reasoning_content``, which this protocol never sends.
        return LLMResult(content="".join(self.content), reasoning="".join(self.reasoning), tool_calls=calls,
                         finish_reason=finish, usage=usage, reasoning_native=False, model=self.model)


def model_ids(data: Any) -> tuple[list[str], str | None]:
    """One page of ``GET /v1/models`` -> ``(ids, cursor for the next page or None)``."""
    items = data.get("data") if isinstance(data, dict) else None
    names = [str(item["id"]) for item in (items if isinstance(items, list) else [])
             if isinstance(item, dict) and item.get("id")]
    more = isinstance(data, dict) and data.get("has_more") and data.get("last_id")
    return names, (str(data["last_id"]) if more else None)
