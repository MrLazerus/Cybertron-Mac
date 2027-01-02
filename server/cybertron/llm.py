"""Streaming chat client (SPEC 4.7).

A provider row picks the wire protocol: ``"openai"`` (the default, described below) or
``"anthropic"`` — the native Messages API, translated to and from the same internal shapes by
:mod:`cybertron.llm_anthropic`. Callers never see the difference.

OpenAI protocol: speaks ``POST {base_url}/chat/completions`` over aiohttp and is deliberately tolerant, because
"OpenAI-compatible" covers DeepSeek, vLLM, TGI, Ollama, llama.cpp, LiteLLM and friends:

* SSE parsing survives keep-alive comments, ``\\r\\n``, events split across TCP chunks,
  multi-line ``data:`` events, a missing ``[DONE]`` and a missing ``usage`` chunk;
* tool calls are assembled by ``index`` whether the arguments arrive in one chunk or fifty;
* ``delta.reasoning_content`` / ``delta.reasoning`` are collected separately from content, and a
  leading ``<think>…</think>`` block inlined in the content is moved to reasoning;
* a server that answers a streaming request with one plain JSON body is accepted;
* 429 / 5xx / connection errors are retried (3 tries, backoff, ``Retry-After`` honoured) as long
  as nothing has been streamed to the caller yet;
* request fields a server refuses are learnt from its 400 and the request is repeated at once:
  ``stream_options``, ``max_tokens`` (newer OpenAI models want ``max_completion_tokens``) and
  ``temperature`` (some models only accept their default). See ``LLMClient.quirks``.

The API key only ever travels in the ``Authorization`` header of these requests (``x-api-key``
for the anthropic protocol).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import socket
import ssl
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

import aiohttp

from . import portguard, vault

log = logging.getLogger("cybertron.llm")

CONNECT_TIMEOUT_S = 20
IDLE_TIMEOUT_S = 300
MAX_TRIES = 3
RETRY_STATUSES = {408, 409, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 529}
MAX_RETRY_AFTER_S = 30.0

PROTOCOLS = ("openai", "anthropic")
# What the web UI stores as the model of a provider saved through LIST MODELS before a model was
# chosen (web/js/provider-presets.js). It is a placeholder, never a model name to send.
MODEL_UNSET = "choose-a-model"
NO_MODEL = ("No model is chosen for this provider yet. Open Settings > LLM providers, pick a model "
            "(LIST MODELS shows what the endpoint offers) and press Save.")
# LLMResult.finish_reason when prompt + output filled the model's context window. Unlike
# "length" the remedy is a shorter conversation, not a higher output limit.
FINISH_CONTEXT = "context_window"

# Things a server turned out not to accept (LLMClient.quirks).
QUIRK_NO_STREAM_OPTIONS = "no_stream_options"
QUIRK_MAX_COMPLETION_TOKENS = "max_completion_tokens"     # send that instead of max_tokens
QUIRK_NO_TEMPERATURE = "no_temperature"
_UNSUPPORTED_RE = re.compile(
    r"unsupported|not supported|does(?: not|n't) support|unrecogni[sz]ed|unknown|unexpected|not allowed|"
    r"not permitted|deprecated|only the default|not compatible|incompatible", re.IGNORECASE)
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+|[\n;]+")


def _field_re(name: str) -> re.Pattern:
    return re.compile(r"(?<![a-z0-9_])%s(?![a-z0-9_])" % re.escape(name))


_MAX_TOKENS_RE = _field_re("max_tokens")
_MAX_COMPLETION_RE = _field_re("max_completion_tokens")
_TEMPERATURE_RE = _field_re("temperature")
_STREAM_OPTIONS_RE = _field_re("stream_options")


def server_said(raw: str) -> tuple[str, str]:
    """``(what the server itself said, the field it named)`` for an error body, lower-cased.

    Validation errors often quote the request back (pydantic's ``input``, a prompt excerpt). Only
    the server's own words may teach the client anything, so from a JSON body this keeps the
    message, code and location of each error and drops the echoed input. A body that is not JSON
    is returned as it is. The second value is OpenAI's ``param`` (``""`` when there is none).
    """
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return (raw or "").lower(), ""
    parts: list[str] = []
    param = ""
    items: list[Any] = [payload]
    if isinstance(payload, dict):
        for key in ("error", "detail", "errors"):
            value = payload.get(key)
            items += value if isinstance(value, list) else [value] if value is not None else []
    elif isinstance(payload, list):         # Gemini wraps its error object in a list
        items = list(payload) + [p["error"] for p in payload if isinstance(p, dict) and "error" in p]
    for item in items:
        if isinstance(item, str):
            parts.append(item)
        if not isinstance(item, dict):
            continue
        loc = item.get("loc")
        if isinstance(loc, list) and loc:
            parts.append(".".join(str(x) for x in loc) + ":")
        for key in ("message", "msg", "code", "type"):
            if isinstance(item.get(key), str):
                parts.append(item[key] if item[key].rstrip().endswith((".", "!", "?")) else item[key] + ".")
        if isinstance(item.get("param"), str) and not param:
            param = item["param"].lower()
    return " ".join(parts).lower(), param


def _refused(field: re.Pattern, said: str, param: str) -> bool:
    """Does the server call this request field unsupported? The field and the complaint have to
    be in one sentence, and when the server names a parameter it has to be this one: an error
    about something else that merely mentions the field (a limit that is too large, a context
    overflow, a quoted prompt) does not count."""
    if param and not field.search(param):
        return False
    return any(field.search(part) and _UNSUPPORTED_RE.search(part) for part in _SENTENCE_RE.split(said))


_MODEL_MISSING_CODE_RE = re.compile(r"(?<![a-z0-9_])model_not_(?:found|exist)(?![a-z0-9_])")


def is_model_missing(status: int | None, said: str, model: str) -> bool:
    """Does this error (``said``: see ``server_said``) mean that the endpoint has no such model?

    Deliberately narrow: "model" has to be followed by the name that was asked for (or a quoted
    one) and the complaint. "404 page not found" and "/v1/models/chat/completions was not found"
    come from a wrong base URL, which needs different advice."""
    if status not in (400, 404) or not said:
        return False
    if _MODEL_MISSING_CODE_RE.search(said):
        return True
    asked = re.escape(model.strip().lower())
    name = r"(?:[`'\"][^`'\"\n]{1,200}[`'\"]" + ("|" + asked if asked else "") + ")"
    start = r"(?<![\w./-])"
    gone = r"(?:(?:was |is |could )?not (?:be )?found|does not exist|doesn't exist)"
    patterns = [
        start + r"model:? (?:name )?" + name + r",? " + gone,           # Ollama, vLLM, OpenAI
        start + r"model (?:does )?not (?:exist|found)\b",               # DeepSeek
        start + r"(?:invalid|unknown) model(?: name| id| identifier)?(?: passed in model=|:? )" + name,     # Mistral, LiteLLM
    ]
    if asked:
        whole = asked + r"(?![\w:/-]|\.\w)"
        patterns += [
            start + r"(?:models/)?" + asked + r" is not found for api version\b",               # Gemini
            start + r"not found the model " + whole,                                          # Moonshot
            start + r"no endpoints found for " + whole,                                       # OpenRouter
        ]
        patterns.append(r"(?<![\w./:-])[`'\"]?" + asked + r"[`'\"]? is not a valid model\b")      # OpenRouter
        if "not_found_error" in said:
            patterns.append(start + r"model: " + asked + r"(?![\w:-])")                         # Anthropic
    text = " ".join(said.split())
    return any(re.search(pattern, text) for pattern in patterns)


def _same_model(a: str, b: str) -> bool:
    """Same model the way Ollama sees it: "x" is "x:latest"."""
    return a.strip().removesuffix(":latest") == b.strip().removesuffix(":latest")

DeltaCallback = Callable[[str, str], None]      # (field: "content"|"reasoning", appended text)


class LLMError(Exception):
    """A request to the model endpoint failed for good."""

    model_missing = False       # the endpoint answered that it does not have the model

    def __init__(self, message: str, status: int | None = None, body: str = "", retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.body = body
        self.retryable = retryable


@dataclass
class LLMResult:
    content: str = ""
    reasoning: str = ""
    tool_calls: list[dict] = field(default_factory=list)   # [{"id","name","arguments": str}]
    finish_reason: str | None = None
    usage: dict = field(default_factory=dict)               # {"prompt_tokens","completion_tokens"}
    reasoning_native: bool = False   # reasoning came in a dedicated field (not <think> tags)
    model: str = ""


# ---------------------------------------------------------------------------------------------
# provider rows
# ---------------------------------------------------------------------------------------------

def _json_field(value: Any, default: Any) -> Any:
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return default
    return parsed if isinstance(parsed, type(default)) else default


@dataclass
class ProviderConfig:
    """Normalised view of a ``providers`` row (raw DB row or already-parsed dict)."""

    id: int | None
    name: str
    base_url: str
    api_key: str
    model: str
    headers: dict
    verify_tls: bool
    vision: bool
    context_tokens: int
    max_output_tokens: int | None
    temperature: float | None
    extra_body: dict
    protocol: str = "openai"

    @classmethod
    def from_row(cls, row: dict) -> "ProviderConfig":
        def _int(value: Any, default: int | None) -> int | None:
            try:
                return int(value) if value not in (None, "") else default
            except (TypeError, ValueError):
                return default

        temperature = row.get("temperature")
        try:
            temperature = float(temperature) if temperature not in (None, "") else None
        except (TypeError, ValueError):
            temperature = None
        verify = row.get("verify_tls")
        headers = _json_field(row.get("headers"), {})
        protocol = str(row.get("protocol") or "openai").strip().lower()
        if protocol not in PROTOCOLS:
            protocol = "openai"
        base_url = str(row.get("base_url") or "").strip().rstrip("/")
        if protocol == "anthropic":
            from . import llm_anthropic
            base_url = llm_anthropic.root_url(base_url)     # no /v1; default api.anthropic.com
        return cls(
            id=row.get("id"),
            name=str(row.get("name") or ""),
            base_url=base_url,
            api_key=str(row.get("api_key") or "").strip(),
            model=_model_name(row.get("model")),
            headers={str(k): str(v) for k, v in headers.items()},
            verify_tls=True if verify is None else bool(verify),
            vision=bool(row.get("vision")),
            context_tokens=_int(row.get("context_tokens"), 64000) or 64000,
            max_output_tokens=_int(row.get("max_output_tokens"), None) or None,
            temperature=temperature,
            extra_body=_json_field(row.get("extra_body"), {}),
            protocol=protocol,
        )


def _model_name(value: Any) -> str:
    """The provider's model, ``""`` when none is chosen yet (see MODEL_UNSET)."""
    name = str(value or "").strip()
    return "" if name == MODEL_UNSET else name


def merge_body(base: dict, extra: dict) -> dict:
    """Merge provider ``extra_body`` into the request. Dicts merge recursively, anything else
    replaces. The conversation itself (``messages``, ``tools``, ``stream``) cannot be overridden."""
    protected = {"messages", "tools", "stream"}
    out = dict(base)
    for key, value in (extra or {}).items():
        if key in protected:
            continue
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge_body(out[key], value) if key not in protected else out[key]
        else:
            out[key] = value
    return out


# ---------------------------------------------------------------------------------------------
# stream decoding helpers
# ---------------------------------------------------------------------------------------------

class SSEParser:
    """Incremental Server-Sent-Events decoder yielding the ``data`` payload of each event.

    Accepts bytes in arbitrary slices. Comment lines (``: keep-alive``) and other fields
    (``event:``, ``id:``, ``retry:``) are ignored. A ``data:`` line that is complete JSON (or
    ``[DONE]``) is emitted immediately, so servers that forget the blank separator line still
    work; multi-line data is joined with ``\\n`` and emitted at the blank line.
    """

    def __init__(self) -> None:
        self._buf = b""
        self._pending: list[str] = []

    def feed(self, chunk: bytes) -> list[str]:
        out: list[str] = []
        self._buf += chunk
        while True:
            nl = self._buf.find(b"\n")
            if nl < 0:
                break
            raw, self._buf = self._buf[:nl], self._buf[nl + 1:]
            self._line(raw.rstrip(b"\r").decode("utf-8", errors="replace"), out)
        return out

    def flush(self) -> list[str]:
        out: list[str] = []
        if self._buf:
            raw, self._buf = self._buf, b""
            self._line(raw.rstrip(b"\r").decode("utf-8", errors="replace"), out)
        if self._pending:
            out.append("\n".join(self._pending))
            self._pending = []
        return out

    def _line(self, line: str, out: list[str]) -> None:
        if line == "":
            if self._pending:
                out.append("\n".join(self._pending))
                self._pending = []
            return
        if line.startswith(":"):
            return
        if line.startswith("data:"):
            data = line[5:]
            if data.startswith(" "):
                data = data[1:]
            self._pending.append(data)
            joined = "\n".join(self._pending)
            stripped = joined.strip()
            if stripped == "[DONE]" or _is_json(stripped):
                out.append(joined)
                self._pending = []
        # any other field: ignore


def _is_json(text: str) -> bool:
    if not text or text[0] not in "{[":
        return False
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


class ThinkSplitter:
    """Routes a leading ``<think>…</think>`` block of streamed content to reasoning.

    Only a block that opens the message (after optional whitespace) is treated as thinking, so
    a model that merely *mentions* the tag later in its answer is left alone. Tags split across
    chunks are handled by holding back the ambiguous tail.
    """

    OPEN = "<think>"
    CLOSE = "</think>"

    def __init__(self) -> None:
        self._state = "start"       # start -> think -> after -> body   (or start -> body)
        self._hold = ""
        self.used = False

    def feed(self, text: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        if not text:
            return out
        data = self._hold + text
        self._hold = ""
        if self._state == "start":
            stripped = data.lstrip()
            if not stripped:
                self._hold = data
                return out
            if stripped.startswith(self.OPEN):
                self._state = "think"
                self.used = True
                data = stripped[len(self.OPEN):]
            elif self.OPEN.startswith(stripped):
                self._hold = data           # could still become "<think>"
                return out
            else:
                self._state = "body"
        if self._state == "think":
            idx = data.find(self.CLOSE)
            if idx >= 0:
                if data[:idx]:
                    out.append(("reasoning", data[:idx]))
                self._state = "after"
                data = data[idx + len(self.CLOSE):]
            else:
                keep = _partial_suffix(data, self.CLOSE)
                if keep:
                    self._hold = data[-keep:]
                    data = data[:-keep]
                if data:
                    out.append(("reasoning", data))
                return out
        if self._state == "after":
            # Swallow the blank lines that separate the thinking block from the answer.
            data = data.lstrip("\r\n")
            if not data:
                return out
            self._state = "body"
        if data:
            out.append(("content", data))
        return out

    def flush(self) -> list[tuple[str, str]]:
        data, self._hold = self._hold, ""
        if not data:
            return []
        return [("reasoning" if self._state == "think" else "content", data)]


def _partial_suffix(data: str, tag: str) -> int:
    """Length of the longest proper prefix of ``tag`` that ``data`` ends with."""
    for size in range(min(len(tag) - 1, len(data)), 0, -1):
        if data.endswith(tag[:size]):
            return size
    return 0


def split_think(content: str) -> tuple[str, str]:
    """Non-streaming variant: returns ``(content_without_think, reasoning)``.

    Also handles templates that put ``<think>`` in the prompt, so the completion starts with the
    thinking text and only contains the closing tag.
    """
    if not content:
        return content, ""
    stripped = content.lstrip()
    if stripped.startswith(ThinkSplitter.OPEN):
        rest = stripped[len(ThinkSplitter.OPEN):]
        idx = rest.find(ThinkSplitter.CLOSE)
        if idx < 0:
            return "", rest.strip()
        return rest[idx + len(ThinkSplitter.CLOSE):].lstrip("\n"), rest[:idx].strip()
    idx = content.find(ThinkSplitter.CLOSE)
    if idx >= 0 and ThinkSplitter.OPEN not in content[:idx]:
        return content[idx + len(ThinkSplitter.CLOSE):].lstrip("\n"), content[:idx].strip()
    return content, ""


class ToolCallAssembler:
    """Builds complete tool calls from streamed deltas (keyed by ``index``)."""

    def __init__(self) -> None:
        self._calls: list[dict] = []
        self._by_index: dict[Any, dict] = {}

    def feed(self, deltas: Any) -> None:
        if not isinstance(deltas, list):
            return
        for delta in deltas:
            if not isinstance(delta, dict):
                continue
            fn = delta.get("function") if isinstance(delta.get("function"), dict) else {}
            call_id = delta.get("id") or ""
            name = fn.get("name") or ""
            args = fn.get("arguments")
            index = delta.get("index")
            if index is None:
                # No index: a chunk that names a function starts a new call, otherwise it
                # continues the most recent one.
                if name or not self._calls:
                    call = self._new(("anon", len(self._calls)))
                else:
                    call = self._calls[-1]
            else:
                call = self._by_index.get(index)
                if call is not None and name and self._starts_new_call(call, str(call_id), str(name), args):
                    # Some servers reuse index 0 for every complete call they emit.
                    call = None
                if call is None:
                    call = self._new(index)
            if call_id and not call["id"]:
                call["id"] = str(call_id)
            if name:
                if not call["name"]:
                    call["name"] = str(name)
                elif call["name"] != name and not call["arguments"]:
                    call["name"] += str(name)      # name streamed in pieces (rare)
            if args is not None:
                if isinstance(args, str):
                    call["arguments"] += args
                else:
                    call["arguments"] = json.dumps(args, ensure_ascii=False)

    @staticmethod
    def _starts_new_call(call: dict, call_id: str, name: str, args: Any) -> bool:
        """Does a delta that names a function, for an index we already hold, begin another call?

        Servers that reuse an index for every complete call do not always send ids, so ids alone
        cannot decide. Servers that repeat the name (and id) on every argument fragment of ONE
        call must not be split either — their stored arguments are still incomplete JSON.
        """
        if call_id and call["id"]:
            return call_id != call["id"]            # both known: the ids decide
        if not call["name"] or not call["arguments"]:
            return False                            # still assembling the head of this call
        if name != call["name"]:
            return True                             # a different function with arguments already in
        if args is None or args == "":
            return False                            # same name, nothing new: a trailing chunk
        try:
            json.loads(call["arguments"])
        except ValueError:
            return False                            # same name, arguments unfinished: a fragment
        return True                                 # same name, previous arguments complete

    def _new(self, key: Any) -> dict:
        call = {"id": "", "name": "", "arguments": ""}
        self._calls.append(call)
        self._by_index[key] = call
        return call

    def result(self) -> list[dict]:
        out = []
        for call in self._calls:
            if not call["name"]:
                continue
            out.append({
                "id": call["id"] or "call_" + uuid.uuid4().hex[:20],
                "name": call["name"].strip(),
                "arguments": call["arguments"] if call["arguments"].strip() else "{}",
            })
        return out


def _text_of(value: Any) -> str:
    """Content may be a string, None, or a list of parts ({"type":"text","text":..})."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for part in value:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        return "".join(parts)
    return str(value)


def _usage_of(raw: Any) -> dict:
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key in ("prompt_tokens", "completion_tokens"):
        try:
            if raw.get(key) is not None:
                out[key] = int(raw[key])
        except (TypeError, ValueError):
            pass
    return out


def _error_text(payload: Any, fallback: str = "") -> str:
    """Pull a human-readable message out of the many error shapes providers use."""
    if isinstance(payload, dict):
        err = payload.get("error", payload.get("detail", payload.get("message")))
        if isinstance(err, dict):
            err = err.get("message") or err.get("msg") or err.get("code") or json.dumps(err)[:500]
        if isinstance(err, list):
            err = json.dumps(err)[:500]
        if err:
            return str(err)
    return fallback


class _Accumulator:
    """Folds stream chunks (or one whole response) into an LLMResult."""

    def __init__(self, on_delta: Optional[DeltaCallback]):
        self.on_delta = on_delta
        self.content: list[str] = []
        self.reasoning: list[str] = []
        self.tools = ToolCallAssembler()
        self.think = ThinkSplitter()
        self.finish_reason: str | None = None
        self.usage: dict = {}
        self.native_reasoning = False
        self.model = ""
        self.emitted = False
        self.saw_chunk = False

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

    def chunk(self, obj: Any) -> None:
        if not isinstance(obj, dict):
            return
        if obj.get("error"):
            raise LLMError("Model endpoint error: " + _error_text(obj, "unknown error"),
                           body=json.dumps(obj)[:2000])
        self.saw_chunk = True
        if obj.get("model") and not self.model:
            self.model = str(obj["model"])
        usage = _usage_of(obj.get("usage"))
        if usage:
            self.usage = usage
        choices = obj.get("choices")
        if not isinstance(choices, list) or not choices:
            return
        choice = choices[0] if isinstance(choices[0], dict) else {}
        # Streaming chunks carry "delta"; a whole response (or a lazy server) carries "message".
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            delta = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        reasoning = delta.get("reasoning_content")
        if reasoning is None:
            reasoning = delta.get("reasoning")
        reasoning = _text_of(reasoning) if not isinstance(reasoning, dict) else ""
        if reasoning:
            self.native_reasoning = True
            self._emit("reasoning", reasoning)
        content = _text_of(delta.get("content"))
        if content:
            for kind, text in self.think.feed(content):
                self._emit(kind, text)
        self.tools.feed(delta.get("tool_calls"))
        if choice.get("finish_reason"):
            self.finish_reason = str(choice["finish_reason"])

    def result(self) -> LLMResult:
        for kind, text in self.think.flush():
            self._emit(kind, text)
        content = "".join(self.content)
        reasoning = "".join(self.reasoning)
        if not self.think.used and "</think>" in content:
            content, extra = split_think(content)
            if extra:
                reasoning = (reasoning + "\n" + extra).strip() if reasoning else extra
        calls = self.tools.result()
        finish = self.finish_reason or ("tool_calls" if calls else "stop")
        return LLMResult(content=content, reasoning=reasoning, tool_calls=calls, finish_reason=finish,
                         usage=self.usage, reasoning_native=self.native_reasoning and bool(reasoning),
                         model=self.model)


# ---------------------------------------------------------------------------------------------
# client
# ---------------------------------------------------------------------------------------------

class LLMClient:
    """One provider endpoint. Pass a shared ``session`` to reuse connections; without one a
    session is opened per request (and TLS verification follows the provider row)."""

    def __init__(self, provider_row: dict | ProviderConfig, session: aiohttp.ClientSession | None = None,
                 backoff_base: float = 1.0, max_tries: int = MAX_TRIES,
                 idle_timeout: float = IDLE_TIMEOUT_S, connect_timeout: float = CONNECT_TIMEOUT_S,
                 stream_options: bool = True, quirks: set[str] | None = None):
        self.cfg = provider_row if isinstance(provider_row, ProviderConfig) else ProviderConfig.from_row(provider_row)
        if vault.unreadable(self.cfg.api_key) or vault.any_unreadable(self.cfg.headers):
            raise LLMError("The API key of this provider is stored encrypted and cannot be read now. Settings > Stored "
                           "secrets says why and what to do.", 503)
        self._session = session
        self.backoff_base = backoff_base
        self.max_tries = max(1, max_tries)
        self.idle_timeout = idle_timeout
        self.connect_timeout = connect_timeout
        # What this server (for this model) turned out not to accept: QUIRK_* names. The set is
        # filled in place as 400s teach us, so a caller that builds a client per request passes
        # the same set every time (keyed by provider + model) and nothing is learnt twice.
        self.quirks: set[str] = quirks if quirks is not None else set()
        # False when the caller already knows this server rejects ``stream_options``.
        if not stream_options:
            self.quirks.add(QUIRK_NO_STREAM_OPTIONS)

    @property
    def anthropic(self) -> bool:
        return self.cfg.protocol == "anthropic"

    @property
    def _no_stream_options(self) -> bool:
        return QUIRK_NO_STREAM_OPTIONS in self.quirks

    @property
    def stream_options_rejected(self) -> bool:
        """True once the server answered 400 to ``stream_options`` (or the caller said it does)."""
        return self._no_stream_options

    # -- plumbing ---------------------------------------------------------------------------
    def _headers(self, stream: bool) -> dict:
        if self.anthropic:
            from . import llm_anthropic
            return llm_anthropic.request_headers(self.cfg.api_key, self.cfg.headers, stream)
        headers = {"Content-Type": "application/json",
                   "Accept": "text/event-stream, application/json" if stream else "application/json"}
        if self.cfg.api_key:
            headers["Authorization"] = "Bearer " + self.cfg.api_key
        headers.update(self.cfg.headers)
        return headers

    def _ssl(self) -> Any:
        # aiohttp 3.9: ssl=False disables verification; None/True is the default context.
        return None if self.cfg.verify_tls else False

    def _timeout(self) -> aiohttp.ClientTimeout:
        return aiohttp.ClientTimeout(total=None, connect=None, sock_connect=self.connect_timeout,
                                     sock_read=self.idle_timeout)

    def _open_session(self) -> tuple[aiohttp.ClientSession, bool]:
        if self._session is not None and not self._session.closed:
            return self._session, False
        return aiohttp.ClientSession(), True

    def build_body(self, messages: list[dict], tools: list[dict] | None, model: str | None,
                   stream: bool, max_tokens: int | None = None) -> dict:
        limit = max_tokens if max_tokens is not None else self.cfg.max_output_tokens
        if self.anthropic:
            from . import llm_anthropic
            return llm_anthropic.build_body(
                model=model or self.cfg.model, messages=messages, tools=tools, stream=stream,
                max_tokens=limit, temperature=self.cfg.temperature, extra_body=self.cfg.extra_body,
                version=llm_anthropic.api_version(self.cfg.headers),
                send_temperature=QUIRK_NO_TEMPERATURE not in self.quirks)
        body: dict[str, Any] = {"model": model or self.cfg.model, "messages": messages, "stream": stream}
        if stream and not self._no_stream_options:
            body["stream_options"] = {"include_usage": True}
        if tools:
            body["tools"] = tools
        if limit:
            body["max_tokens"] = int(limit)
        if self.cfg.temperature is not None:
            body["temperature"] = self.cfg.temperature
        body = merge_body(body, self.cfg.extra_body)
        if not body.get("stream"):
            body.pop("stream_options", None)
        # After the merge, so a value that came from extra_body follows what was learnt too.
        if QUIRK_MAX_COMPLETION_TOKENS in self.quirks and "max_tokens" in body:
            limit = body.pop("max_tokens")
            body.setdefault("max_completion_tokens", limit)
        if QUIRK_NO_TEMPERATURE in self.quirks:
            body.pop("temperature", None)
        return body

    def _learn(self, exc: LLMError, body: dict, flipped: set[str]) -> bool:
        """Did this 400 say that a field we sent is not accepted here? If so remember it in
        ``quirks`` and return True: the request is repeated at once, without that field.

        Only the server's own words count (``server_said``: no echoed request content), and the
        field has to be the thing it calls unsupported (``_refused``). ``flipped`` holds what
        this ``chat()`` call already changed, so each rule fires at most once per call and two
        contradicting errors cannot loop.
        """
        if exc.status not in (400, 422):
            return False
        # _http_error read the whole body; ``exc.body`` is only its first 4000 characters.
        said, param = getattr(exc, "said", None) or server_said(exc.body or str(exc))
        if (_STREAM_OPTIONS_RE.search(said + " " + param) and "stream_options" in body
                and "stream_options" not in flipped):
            # Older servers reject the usage option.
            flipped.add("stream_options")
            self.quirks.add(QUIRK_NO_STREAM_OPTIONS)
            return True
        if exc.status == 400 and not self.anthropic and "max_tokens" not in flipped:
            # "Unsupported parameter: 'max_tokens' ... Use 'max_completion_tokens' instead."
            # (A limit that is merely too large names the field too, but not as unsupported.)
            if "max_tokens" in body and _refused(_MAX_TOKENS_RE, said, param):
                flipped.add("max_tokens")
                self.quirks.add(QUIRK_MAX_COMPLETION_TOKENS)
                return True
            if "max_completion_tokens" in body and _refused(_MAX_COMPLETION_RE, said, param):
                flipped.add("max_tokens")           # this server wants the classic name back
                self.quirks.discard(QUIRK_MAX_COMPLETION_TOKENS)
                return "max_completion_tokens" not in self.cfg.extra_body
        if ("temperature" in body and QUIRK_NO_TEMPERATURE not in self.quirks
                and _refused(_TEMPERATURE_RE, said, param)):
            self.quirks.add(QUIRK_NO_TEMPERATURE)
            return True
        return False

    # -- chat -------------------------------------------------------------------------------
    async def chat(self, messages: list[dict], tools: list[dict] | None = None, model: str | None = None,
                   on_delta: Optional[DeltaCallback] = None, stream: bool = True,
                   max_tokens: int | None = None) -> LLMResult:
        if not self.cfg.base_url:
            raise LLMError("The provider has no base URL configured.")
        if not _model_name(model or self.cfg.model):
            raise LLMError(NO_MODEL)
        if self.anthropic:
            from . import llm_anthropic
            url = self.cfg.base_url + "/v1/messages"
            new_acc: Callable[[Optional[DeltaCallback]], Any] = llm_anthropic.MessageAccumulator
        else:
            url = self.cfg.base_url + "/chat/completions"
            new_acc = _Accumulator
        squatter = portguard.squatter_error(url)
        if squatter:
            raise LLMError(squatter)
        session, own = self._open_session()
        try:
            last: LLMError | None = None
            attempt = 0
            flipped: set[str] = set()
            while attempt < self.max_tries:
                attempt += 1
                acc = new_acc(on_delta)
                body = self.build_body(messages, tools, model, stream, max_tokens)
                try:
                    return await self._once(session, url, body, acc)
                except asyncio.CancelledError:
                    raise
                except LLMError as exc:
                    last = exc
                    if not acc.emitted and self._learn(exc, body, flipped):
                        attempt -= 1            # a field the server refuses: go again for free
                        continue
                    if not exc.retryable or acc.emitted or attempt >= self.max_tries:
                        raise
                    delay = getattr(exc, "retry_after", None)
                    if delay is None:
                        delay = self.backoff_base * (3 ** (attempt - 1))
                    log.warning("LLM request failed (%s); retry %d/%d in %.1fs", exc, attempt,
                                self.max_tries - 1, delay)
                    await asyncio.sleep(delay)
            raise last or LLMError("The model request failed.")
        finally:
            if own:
                await session.close()

    async def _once(self, session: aiohttp.ClientSession, url: str, body: dict, acc: Any) -> LLMResult:
        try:
            async with session.post(url, json=body, headers=self._headers(bool(body.get("stream"))),
                                    ssl=self._ssl(), timeout=self._timeout()) as resp:
                if resp.status >= 400:
                    raw = (await resp.content.read(65536)).decode("utf-8", errors="replace")
                    raise self._http_error(resp, raw, str(body.get("model") or ""))
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "text/event-stream" in ctype:
                    await self._read_sse(resp, acc)
                else:
                    await self._read_sniff(resp, acc)
        except LLMError:
            raise
        except asyncio.TimeoutError as exc:
            raise LLMError("Timed out waiting for the model endpoint (%s)." % url, retryable=True) from exc
        except (aiohttp.ClientSSLError, ssl.SSLError) as exc:
            raise LLMError("TLS error talking to the model endpoint: %s. If it uses a private "
                           "certificate, turn off 'verify TLS' for this provider." % exc) from exc
        except aiohttp.ClientPayloadError as exc:
            raise LLMError("The model stream was cut off: %s" % exc, retryable=True) from exc
        except (aiohttp.ClientConnectionError, ConnectionError, OSError) as exc:
            raise LLMError("Cannot reach the model endpoint %s: %s%s" % (url, exc, _host_hint(url, exc)),
                           retryable=True) from exc
        except aiohttp.ClientError as exc:
            raise LLMError("Model request failed: %s" % exc) from exc
        if not acc.saw_chunk:
            raise LLMError("The model endpoint returned an empty response.", retryable=True)
        return acc.result()

    def _http_error(self, resp: aiohttp.ClientResponse, raw: str, model: str = "") -> LLMError:
        detail = raw.strip()
        try:
            detail = _error_text(json.loads(raw), detail)
        except ValueError:
            pass
        detail = " ".join(detail.split())[:600] or resp.reason or ""
        said = server_said(raw)
        missing = is_model_missing(resp.status, said[0], model)
        hint = ""
        if missing:
            pass                                    # the base URL is fine: see explain_error
        elif resp.status in (401, 403):
            hint = " Check the provider's API key."
        elif resp.status == 404 and self.anthropic:
            hint = " Check the model name and the base URL (https://api.anthropic.com, without /v1/messages)."
        elif resp.status == 404:
            hint = " Check the base URL (it usually ends in /v1) and the model name."
        elif resp.status == 400 and self.anthropic and "extra inputs are not permitted" in detail.lower():
            hint = " The Messages API does not know that field: remove it from the provider's extra body."
        err = LLMError("Model endpoint returned HTTP %d: %s%s" % (resp.status, detail, hint),
                       status=resp.status, body=raw[:4000], retryable=resp.status in RETRY_STATUSES)
        err.said = said                             # type: ignore[attr-defined]
        err.model_missing = missing
        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            try:
                err.retry_after = max(0.0, min(float(retry_after), MAX_RETRY_AFTER_S))  # type: ignore[attr-defined]
            except ValueError:
                pass
        return err

    @staticmethod
    def _data(payload: str, acc: Any) -> bool:
        """Handle one SSE data payload. Returns True when the stream is finished."""
        text = payload.strip()
        if not text:
            return False
        if text == "[DONE]":
            return True
        try:
            obj = json.loads(text)
        except ValueError:
            log.debug("skipping undecodable stream chunk: %.200s", text)
            return False
        acc.chunk(obj)
        return bool(getattr(acc, "done", False))     # Messages API: message_stop ends the stream

    async def _read_sse(self, resp: aiohttp.ClientResponse, acc: Any) -> None:
        parser = SSEParser()
        async for chunk in resp.content.iter_any():
            for payload in parser.feed(chunk):
                if self._data(payload, acc):
                    return
        for payload in parser.flush():
            if self._data(payload, acc):
                return

    def _read_json(self, raw: bytes, acc: Any) -> None:
        try:
            obj = json.loads(raw.decode("utf-8", errors="replace"))
        except ValueError as exc:
            raise LLMError("The model endpoint returned invalid JSON.", body=raw[:2000].decode("utf-8", "replace")) from exc
        acc.chunk(obj)

    async def _read_sniff(self, resp: aiohttp.ClientResponse, acc: Any) -> None:
        """Content-Type is missing or odd: decide from the first bytes."""
        head = b""
        parser: SSEParser | None = None
        async for chunk in resp.content.iter_any():
            if parser is None:
                head += chunk
                probe = head.lstrip()
                if not probe:
                    continue
                if probe[:1] in (b"{", b"["):
                    continue                # plain JSON: keep collecting the whole body
                parser = SSEParser()
                chunk, head = head, b""
            for payload in parser.feed(chunk):
                if self._data(payload, acc):
                    return
        if parser is None:
            if head.strip():
                self._read_json(head, acc)
            return
        for payload in parser.flush():
            if self._data(payload, acc):
                return

    # -- models -----------------------------------------------------------------------------
    async def list_models(self) -> list[str]:
        """``GET {base_url}/models`` → model ids; ``[]`` on any failure. (Anthropic protocol:
        ``GET {root}/v1/models``, following its pagination.)"""
        if not self.cfg.base_url:
            return []
        squatter = portguard.squatter_error(self.cfg.base_url)
        if squatter:
            log.warning("not listing models: %s", squatter)
            return []
        session, own = self._open_session()
        try:
            timeout = aiohttp.ClientTimeout(total=30, sock_connect=self.connect_timeout)
            if self.anthropic:
                return await self._list_models_anthropic(session, timeout)
            async with session.get(self.cfg.base_url + "/models", headers=self._headers(False),
                                   ssl=self._ssl(), timeout=timeout) as resp:
                if resp.status >= 400:
                    return []
                data = json.loads((await resp.read()).decode("utf-8", errors="replace"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.info("listing models failed for %s: %s", self.cfg.base_url, exc)
            return []
        finally:
            if own:
                await session.close()
        items = data.get("data") if isinstance(data, dict) else data
        if not isinstance(items, list) and isinstance(data, dict):
            items = data.get("models")
        names: list[str] = []
        for item in items if isinstance(items, list) else []:
            if isinstance(item, str):
                name = item
            elif isinstance(item, dict):
                name = item.get("id") or item.get("name") or item.get("model") or ""
            else:
                name = ""
            if name and name not in names:
                names.append(str(name))
        return sorted(names)

    async def _list_models_anthropic(self, session: aiohttp.ClientSession, timeout: aiohttp.ClientTimeout) -> list[str]:
        from . import llm_anthropic
        names: list[str] = []
        cursor: str | None = None
        for _ in range(10):                         # 1000 per page: far more than exists
            params = {"limit": "1000"}
            if cursor:
                params["after_id"] = cursor
            async with session.get(self.cfg.base_url + "/v1/models", params=params, headers=self._headers(False),
                                   ssl=self._ssl(), timeout=timeout) as resp:
                if resp.status >= 400:
                    break
                data = json.loads((await resp.read()).decode("utf-8", errors="replace"))
            page, cursor = llm_anthropic.model_ids(data)
            names += [n for n in page if n not in names]
            if not cursor:
                break
        return sorted(names)


def _host_hint(url: str, exc: BaseException) -> str:
    """Advice for a host name that does not resolve (aiohttp >= 3.10 has its own class for it)."""
    dns_error = getattr(aiohttp, "ClientConnectorDNSError", ())
    if not (isinstance(exc, dns_error) or isinstance(getattr(exc, "os_error", exc), socket.gaierror)):
        return ""
    # A wrong name and a grid without a network look the same here, so both are named.
    return (' The host name "%s" cannot be found. Check the provider\'s base URL in Settings > LLM Providers, '
            "and that the grid has a network connection."
            % (urlsplit(url).hostname or ""))


def explain_error(exc: LLMError, provider: ProviderConfig, override: str = "") -> str:
    """The text a user reads for ``exc``. A model the endpoint does not have is put down to the
    setting it came from: the program's Model override, or the provider's own model."""
    if not exc.model_missing:
        return str(exc)
    name = " ".join(provider.name.split())
    override = " ".join(override.split())
    if override and not _same_model(override, provider.model):
        text = 'This program\'s Model override is "%s", but the provider "%s" has no such model. ' % (override, name)
        text += ("Clear Model override in the program's settings to use the provider's model (%s)." % provider.model
                 if provider.model else "Choose one it offers in the program's settings.")
    else:
        text = ('The provider "%s" has no model called "%s". Choose one it offers in Settings > LLM Providers%s.'
                % (name, override or provider.model,
                   ", and clear Model override in the program's settings" if override else ""))
    said = str(exc)
    return "%s (%s)" % (text, said if len(said) <= 240 else said[:239] + "…")


# ---------------------------------------------------------------------------------------------
# provider self-test
# ---------------------------------------------------------------------------------------------

_PING_TOOL = {
    "type": "function",
    "function": {
        "name": "ping",
        "description": "Connectivity check. Call it with the value you are told to send.",
        "parameters": {
            "type": "object",
            "properties": {"value": {"type": "string", "description": "The value to send."}},
            "required": ["value"],
        },
    },
}


async def test_provider(provider_row: dict, session: aiohttp.ClientSession | None = None,
                        backoff_base: float = 1.0, override: str = "") -> dict:
    """Backs ``POST /api/providers/{id}/test`` and, with a program's Model ``override``,
    ``POST /api/programs/{id}/model-test``.

    1. a plain completion → ``ok`` / ``detail`` (reply text or the error) / ``latency_ms``;
    2. a trivial forced-by-instruction tool call → ``tools_ok`` (programs cannot work without it).
    """
    client = LLMClient(provider_row, session=session, backoff_base=backoff_base, max_tries=2)
    # Claude models that always think spend part of the limit on thinking before any text.
    cap_text, cap_tool = (2048, 2048) if client.anthropic else (512, 1024)
    started = time.monotonic()
    out = {"ok": False, "detail": "", "latency_ms": 0, "tools_ok": False}
    try:
        reply = await client.chat(
            [{"role": "user", "content": "Connection test. Reply with the single word: pong"}],
            model=override or None, max_tokens=min(client.cfg.max_output_tokens or cap_text, cap_text))
    except LLMError as exc:
        out["detail"] = explain_error(exc, client.cfg, override)
        out["latency_ms"] = int((time.monotonic() - started) * 1000)
        return out
    out["latency_ms"] = int((time.monotonic() - started) * 1000)
    out["ok"] = True
    text = reply.content.strip() or reply.reasoning.strip()
    out["detail"] = text[:500] if text else "(the model answered with no text)"
    try:
        probe = await client.chat(
            [{"role": "user", "content": "Call the `ping` tool now with value \"ok\". Do not answer in text."}],
            tools=[_PING_TOOL], model=override or None,
            max_tokens=min(client.cfg.max_output_tokens or cap_tool, cap_tool))
        out["tools_ok"] = any(call["name"] == "ping" for call in probe.tool_calls)
        if not out["tools_ok"]:
            out["detail"] += "  [warning: the model did not make a tool call — programs need tool calling]"
    except LLMError as exc:
        out["detail"] += "  [tool calling failed: %s]" % explain_error(exc, client.cfg, override)[:300]
    return out


test_provider.__test__ = False      # not a pytest test, despite the name


async def list_models(provider_row: dict, session: aiohttp.ClientSession | None = None) -> list[str]:
    return await LLMClient(provider_row, session=session).list_models()


# ---------------------------------------------------------------------------------------------
# speech to text (POST /api/transcribe)
# ---------------------------------------------------------------------------------------------

TRANSCRIBE_TIMEOUT_S = 120
NO_TRANSCRIPTION = "This provider does not offer speech to text"
# Recording types the grid forwards, and the file name extension the transcription endpoint
# expects for each (it goes by the name: flac, m4a, mp3, mp4, mpeg, mpga, oga, ogg, wav, webm).
AUDIO_EXTENSIONS = {
    "audio/webm": "webm", "video/webm": "webm",
    "audio/ogg": "ogg", "application/ogg": "ogg",
    "audio/mp4": "mp4", "video/mp4": "mp4", "audio/x-m4a": "m4a", "audio/m4a": "m4a",
    "audio/mpeg": "mp3", "audio/mp3": "mp3",
    "audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav",
    "audio/flac": "flac", "audio/x-flac": "flac",
}


class TranscriptionError(LLMError):
    """Speech to text failed. ``reply_status`` is the status the API answers with (the
    provider's own status is in ``status``): 502 for anything the provider did, 504 when it
    did not answer in time, 409 for a provider that cannot transcribe at all."""

    def __init__(self, message: str, reply_status: int = 502, status: int | None = None):
        super().__init__(message, status=status)
        self.reply_status = reply_status


def audio_filename(mime: str) -> str:
    return "speech." + AUDIO_EXTENSIONS.get((mime or "").split(";")[0].strip().lower(), "webm")


async def transcribe(provider_row: dict, audio: bytes, mime: str, model: str, language: str = "",
                     session: aiohttp.ClientSession | None = None,
                     timeout: float = TRANSCRIBE_TIMEOUT_S) -> str:
    """``POST {base_url}/audio/transcriptions`` (multipart: file, model, optional language) with
    the provider's key, headers and TLS setting, the way chat requests go. Returns the text.

    Neither the audio nor the text is logged or kept. ``language`` is a BCP-47 tag (en-US); the
    endpoint wants ISO-639-1, so only its first part is sent."""
    client = LLMClient(provider_row, session=session)
    cfg = client.cfg
    if client.anthropic:
        raise TranscriptionError("Claude-protocol providers have no speech-to-text API. Pick an "
                                 "OpenAI-compatible provider in Settings > Speech to text.", 409)
    if not cfg.base_url:
        raise TranscriptionError("The provider has no base URL configured.", 409)
    url = cfg.base_url + "/audio/transcriptions"
    squatter = portguard.squatter_error(url)
    if squatter:
        raise TranscriptionError(squatter)
    form = aiohttp.FormData()
    form.add_field("file", audio, filename=audio_filename(mime), content_type=(mime or "audio/webm").split(";")[0])
    form.add_field("model", model)
    lang = (language or "").split("-")[0].strip().lower()
    if lang:
        form.add_field("language", lang)
    form.add_field("response_format", "json")
    headers = {"Accept": "application/json"}
    if cfg.api_key:
        headers["Authorization"] = "Bearer " + cfg.api_key
    # The multipart body writes its own Content-Type (with the boundary).
    headers.update({k: v for k, v in cfg.headers.items() if k.lower() not in ("content-type", "content-length")})
    own = session is None or session.closed
    http = aiohttp.ClientSession() if own else session
    try:
        async with http.post(url, data=form, headers=headers, ssl=client._ssl(),
                             timeout=aiohttp.ClientTimeout(total=timeout, sock_connect=client.connect_timeout)) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if resp.status >= 400:
                raw = await _read_capped(resp, 64 * 1024, truncate=True)
                raise _transcription_http_error(resp.status, raw.decode("utf-8", errors="replace"))
            raw = await _read_capped(resp, 1024 * 1024)
    except TranscriptionError:
        raise
    except asyncio.TimeoutError as exc:
        raise TranscriptionError("The provider did not answer in time (%d s)." % int(timeout), 504) from exc
    except (aiohttp.ClientSSLError, ssl.SSLError) as exc:
        raise TranscriptionError("TLS error talking to the provider: %s. If it uses a private certificate, "
                                 "turn off 'verify TLS' for this provider." % exc) from exc
    except (aiohttp.ClientConnectionError, ConnectionError, OSError) as exc:
        raise TranscriptionError("Cannot reach the provider at %s: %s" % (url, exc)) from exc
    except aiohttp.ClientError as exc:
        raise TranscriptionError("The speech-to-text request failed: %s" % exc) from exc
    finally:
        if own:
            await http.close()
    body = raw.decode("utf-8", errors="replace")
    if "json" in ctype or body.lstrip()[:1] == "{":
        try:
            data = json.loads(body)
        except ValueError as exc:
            raise TranscriptionError("The provider answered with invalid JSON.") from exc
        text = data.get("text") if isinstance(data, dict) else None
        if not isinstance(text, str):
            raise TranscriptionError("The provider's answer carries no text.")
        return text.strip()
    return body.strip()          # response_format ignored: plain text


async def _read_capped(resp: aiohttp.ClientResponse, limit: int, truncate: bool = False) -> bytes:
    """The whole body up to EOF, however many chunks it comes in. Past ``limit`` bytes: the
    first ``limit`` bytes when ``truncate``, otherwise a TranscriptionError."""
    buf = bytearray()
    async for part in resp.content.iter_chunked(65536):
        buf += part
        if len(buf) > limit:
            if truncate:
                return bytes(buf[:limit])
            raise TranscriptionError("The provider answer is too large.")
    return bytes(buf)


def _transcription_http_error(status: int, raw: str) -> TranscriptionError:
    detail = raw.strip()
    try:
        detail = _error_text(json.loads(raw), detail)
    except ValueError:
        pass
    detail = " ".join(detail.split())[:300]
    if status in (404, 405, 501):
        message = "%s (its /audio/transcriptions answered HTTP %d)." % (NO_TRANSCRIPTION, status)
    elif status in (401, 403):
        message = ("The provider refused the request (HTTP %d). Check its API key in Settings > LLM providers."
                   % status)
    elif status == 413:
        message = "The recording is too large for the provider (HTTP 413)."
    elif status == 429:
        message = "The provider is rate limiting (HTTP 429). Try again in a moment."
    else:
        message = "The provider answered HTTP %d%s" % (status, (": " + detail) if detail else ".")
    return TranscriptionError(message, 502, status=status)
