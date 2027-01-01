"""Context budgeting for the agent loop (SPEC 4.7 "Context").

Everything here works on plain OpenAI-format message dicts and is free of I/O apart from the
summariser callback, so it is easy to test:

* :func:`estimate_tokens` — chars / 3.5 (the runtime calibrates this against the provider's
  real ``usage.prompt_tokens`` and passes the result in as ``ratio``);
* :func:`sanitize` — make a transcript valid again (every assistant ``tool_calls`` message is
  directly followed by exactly its tool results; orphan tool messages are dropped);
* :func:`clip_tool_results` — shorten old, bulky tool output;
* :func:`choose_split` — where to cut so no assistant tool_calls message is separated from its
  results;
* :func:`compact` — clip, then replace the oldest turns with a summary written by the model
  (falling back to a mechanical digest if the model call fails), and as a last resort cut
  oversized message bodies (:func:`hard_clip`), so a run can never wedge on a full context.

Keys starting with ``_`` on a message are private to the server (``_summary``, ``_image_msg``…)
and are preserved here; the runtime strips them before a request goes out.

A result of ``team_inbox`` (``_team``) holds another program's text and is never cut in the middle or
summarised: half of it could pass for the program's own words. It is replaced as a whole by a line that
says which messages it was, so that the program can read them again.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Awaitable, Callable

log = logging.getLogger("cybertron.compact")

CHARS_PER_TOKEN = 3.5
COMPACT_AT = 0.75               # start compacting above this share of context_tokens
KEEP_TAIL_SHARE = 0.40          # share of the history budget the kept recent turns may use
MIN_HISTORY_SHARE = 0.20        # history always gets at least this share of the context
CLIP_TOOL_CHARS = 2000
CLIP_KEEP_RECENT = 6            # most recent messages whose tool results are left alone
IMAGE_TOKENS = 1500
SUMMARY_TAG = "[Summary of the earlier conversation — older messages were condensed to save context]"
INTERRUPTED_RESULT = "No result: the call was interrupted before it finished."
DEFAULT_OUTPUT_RESERVE = 8192   # assumed when a provider row has no max_output_tokens
SAFETY_SHARE = 0.02             # of the context, kept free on top of the output reserve
MAX_RATIO = 6.0                 # real tokens per estimated token (dense CJK is about 5)
HARD_CLIP_NOTE = "chars cut to fit the model's context window"

Summarizer = Callable[[list[dict]], Awaitable[str]]

SUMMARY_SYSTEM = (
    "You condense the working transcript of an autonomous AI program on the Cybertron grid, which "
    "works on its own desktop, so it can keep working with a smaller context. Write a faithful, "
    "dense summary for the program itself."
)

SUMMARY_INSTRUCTIONS = """Summarise the transcript above for your own future use. You will continue the work with only this summary plus the most recent messages, so keep everything you would need:

1. **User goals** — every request and constraint the user gave, in their words where it matters, and which are done vs. still open.
2. **State of the work** — what has been completed, what is in progress, and the very next step.
3. **Facts discovered** — URLs, file paths, commands that worked, account/page state, names, numbers, error messages and how they were resolved. Be specific; copy exact values.
4. **Desktop/browser state** — which apps, tabs and directories were last in use.
5. **Pitfalls** — approaches that failed and should not be retried.

Do not include secrets (passwords, tokens, keys). Do not address the user. Plain markdown, at most about 600 words."""


# -- measuring --------------------------------------------------------------------------------

def message_chars(msg: dict) -> int:
    total = 16
    content = msg.get("content")
    if isinstance(content, str):
        total += len(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image_url":
                total += int(IMAGE_TOKENS * CHARS_PER_TOKEN)
            elif isinstance(part, dict):
                total += len(str(part.get("text") or ""))
    reasoning = msg.get("reasoning_content")
    if isinstance(reasoning, str):
        total += len(reasoning)
    for call in msg.get("tool_calls") or []:
        fn = call.get("function") or {}
        total += 24 + len(str(fn.get("name") or "")) + len(str(fn.get("arguments") or ""))
    return total


def estimate_tokens(messages: list[dict] | str | Any) -> int:
    """chars / 3.5. Accepts a message list, a string, or any JSON-able object (tool schemas)."""
    if isinstance(messages, str):
        chars = len(messages)
    elif isinstance(messages, list) and all(isinstance(m, dict) and "role" in m for m in messages):
        chars = sum(message_chars(m) for m in messages)
    else:
        chars = len(json.dumps(messages, ensure_ascii=False))
    return int(chars / CHARS_PER_TOKEN) + 1


# -- validity ---------------------------------------------------------------------------------

def _call_ids(msg: dict) -> list[str]:
    return [str(call.get("id")) for call in (msg.get("tool_calls") or []) if call.get("id")]


def sanitize(messages: list[dict], missing_text: str = INTERRUPTED_RESULT) -> list[dict]:
    """Return a transcript every OpenAI-compatible server accepts.

    * each assistant message with ``tool_calls`` is followed immediately by one tool message per
      call id, in call order (missing ones are synthesised with ``missing_text``);
    * tool messages that answer no pending call are dropped;
    * assistant messages with neither content nor tool calls are dropped.
    """
    out: list[dict] = []
    i = 0
    n = len(messages)
    while i < n:
        msg = messages[i]
        role = msg.get("role")
        if role == "tool":
            i += 1                      # orphan (its assistant message is gone)
            continue
        if role == "assistant":
            ids = _call_ids(msg)
            if not ids:
                if msg.get("tool_calls"):
                    msg = {k: v for k, v in msg.items() if k != "tool_calls"}
                if not msg.get("content"):
                    i += 1
                    continue
                out.append(msg)
                i += 1
                continue
            out.append(msg)
            results: dict[str, dict] = {}
            j = i + 1
            while j < n and messages[j].get("role") == "tool":
                tid = str(messages[j].get("tool_call_id") or "")
                if tid in ids and tid not in results:
                    results[tid] = messages[j]
                j += 1
            for tid in ids:
                out.append(results.get(tid) or {"role": "tool", "tool_call_id": tid, "content": missing_text})
            i = j
            continue
        out.append(msg)
        i += 1
    return out


def dangling_call_ids(messages: list[dict]) -> list[str]:
    """Call ids of the last assistant tool_calls message that have no tool result yet."""
    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if msg.get("role") == "tool":
            continue
        if msg.get("role") != "assistant" or not msg.get("tool_calls"):
            return []
        answered = {str(m.get("tool_call_id")) for m in messages[i + 1:] if m.get("role") == "tool"}
        return [tid for tid in _call_ids(msg) if tid not in answered]
    return []


# -- clipping ---------------------------------------------------------------------------------

def clip_text(text: str, limit: int, note: str = "chars clipped") -> str:
    """Keep the head and the tail of ``text`` and mark the cut."""
    if not isinstance(text, str) or len(text) <= limit:
        return text
    head = int(limit * 0.7)
    tail = max(0, limit - head)
    cut = len(text) - head - tail
    return text[:head] + "\n… [%d %s] …\n" % (cut, note) + (text[-tail:] if tail else "")


def team_text(msg: dict) -> str:
    """What stands for a result of ``team_inbox`` that is not shown."""
    return str(msg["_team"].get("text") or "Messages from other programs. Read them again with team_inbox.")


def _shorter(msg: dict, limit: int, note: str = "chars clipped") -> dict:
    """A copy with its text cut to ``limit`` characters."""
    if isinstance(msg.get("_team"), dict):
        return {**{k: v for k, v in msg.items() if k != "_team"}, "content": team_text(msg)}
    return dict(msg, content=clip_text(msg["content"], limit, note))


def clip_tool_results(messages: list[dict], limit: int = CLIP_TOOL_CHARS,
                      keep_recent: int = CLIP_KEEP_RECENT) -> tuple[list[dict], list[int]]:
    """Clip tool results older than the last ``keep_recent`` messages to ``limit`` chars.

    Returns ``(new_list, changed_indexes)``; unchanged messages are the same objects.
    """
    out = list(messages)
    changed: list[int] = []
    for i in range(max(0, len(out) - keep_recent)):
        msg = out[i]
        content = msg.get("content")
        if msg.get("role") == "tool" and isinstance(content, str) and len(content) > limit + 200:
            out[i] = _shorter(msg, limit, "chars of old tool output clipped")
            changed.append(i)
    return out, changed


# -- splitting --------------------------------------------------------------------------------

def is_boundary(messages: list[dict], index: int) -> bool:
    """True when cutting *before* ``messages[index]`` keeps tool-call groups whole."""
    if index <= 0 or index >= len(messages):
        return False
    return messages[index].get("role") != "tool"


def choose_split(messages: list[dict], keep_tokens: int, min_keep: int = 2) -> int:
    """Index ``s`` such that ``messages[:s]`` gets summarised and ``messages[s:]`` is kept.

    Walks back from the end keeping as many recent messages as fit in ``keep_tokens`` (but at
    least ``min_keep``), then moves the cut to a boundary that does not separate an assistant
    tool_calls message from its results. Returns 0 when nothing can be summarised.
    """
    n = len(messages)
    if n <= min_keep:
        return 0
    budget_chars = keep_tokens * CHARS_PER_TOKEN
    used = 0.0
    split = n
    for i in range(n - 1, -1, -1):
        used += message_chars(messages[i])
        if used > budget_chars and (n - i) > min_keep:
            break
        split = i
    split = max(1, min(split, n - 1))
    # Prefer moving the cut later (smaller tail) until it is clean…
    s = split
    while s < n and not is_boundary(messages, s):
        s += 1
    if s < n:
        return s
    # …otherwise earlier (the last group is one big tool exchange we must keep whole).
    s = split
    while s > 0 and not is_boundary(messages, s):
        s -= 1
    return s


# -- summarising ------------------------------------------------------------------------------

def render_transcript(messages: list[dict], per_message: int = 1500, total: int = 60000) -> str:
    """Flatten messages into text for the summariser, newest content favoured when over budget."""
    blocks: list[str] = []
    for msg in messages:
        role = msg.get("role")
        content = msg.get("content")
        if isinstance(content, list):
            content = " ".join(str(p.get("text") or "[image]") for p in content if isinstance(p, dict))
        content = clip_text(str(content or ""), per_message)
        if isinstance(msg.get("_team"), dict):
            content = team_text(msg)
        if msg.get("_summary"):
            blocks.append("EARLIER SUMMARY:\n" + content)
        elif msg.get("_team_notice"):
            blocks.append("SERVER NOTICE:\n" + content)
        elif role == "user":
            blocks.append("USER:\n" + content)
        elif role == "assistant":
            lines = [content] if content.strip() else []
            for call in msg.get("tool_calls") or []:
                fn = call.get("function") or {}
                lines.append("→ tool call %s(%s)" % (fn.get("name"), clip_text(str(fn.get("arguments") or ""), 400)))
            blocks.append("PROGRAM:\n" + "\n".join(lines))
        elif role == "tool":
            blocks.append("TOOL RESULT:\n" + content)
    text = "\n\n".join(blocks)
    if len(text) > total:
        # Old summary/goals live at the start, the freshest state at the end: keep both ends.
        text = text[: total // 3] + "\n\n… [middle of the transcript omitted] …\n\n" + text[-(total * 2 // 3):]
    return text


def fallback_summary(messages: list[dict]) -> str:
    """Mechanical digest used when the model cannot be asked for a summary."""
    lines: list[str] = []
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, str) or not content.strip() or msg.get("_team_notice"):
            continue
        if msg.get("_summary"):
            lines.append(clip_text(content.replace(SUMMARY_TAG, "").strip(), 3000))
        elif msg.get("role") == "user":
            lines.append("- The user said: " + clip_text(" ".join(content.split()), 600))
        elif msg.get("role") == "assistant":
            lines.append("- You replied: " + clip_text(" ".join(content.split()), 300))
    tools: dict[str, int] = {}
    for msg in messages:
        for call in msg.get("tool_calls") or []:
            name = str((call.get("function") or {}).get("name") or "?")
            tools[name] = tools.get(name, 0) + 1
    if tools:
        lines.append("- Tools used so far: " + ", ".join("%s ×%d" % item for item in sorted(tools.items())))
    return "\n".join(lines) or "(no earlier text content)"


def summary_message(text: str) -> dict:
    return {"role": "user", "content": SUMMARY_TAG + "\n\n" + text.strip(), "_summary": True}


def summary_request(head: list[dict], context_tokens: int, ratio: float = 1.0) -> list[dict]:
    """The messages sent to the model to obtain a summary of ``head``."""
    room_chars = int(max(4000, context_tokens * 0.5 / clamp_ratio(ratio)) * CHARS_PER_TOKEN)
    transcript = render_transcript(head, total=min(room_chars, 200000))
    return [
        {"role": "system", "content": SUMMARY_SYSTEM},
        {"role": "user", "content": "<transcript>\n" + transcript + "\n</transcript>\n\n" + SUMMARY_INSTRUCTIONS},
    ]


# -- budget -----------------------------------------------------------------------------------

def clamp_ratio(ratio: float) -> float:
    """Real tokens per estimated token, kept within sane bounds (never below the plain estimate)."""
    try:
        ratio = float(ratio)
    except (TypeError, ValueError):
        return 1.0
    if ratio != ratio:                  # NaN
        return 1.0
    return max(1.0, min(ratio, MAX_RATIO))


def _reserve(context_tokens: int, reserve_tokens: int) -> int:
    """Room held back for the model's answer; a misconfigured value cannot eat the whole context."""
    return max(0, min(int(reserve_tokens or 0), context_tokens // 2))


def history_limit(context_tokens: int, overhead_tokens: int = 0, reserve_tokens: int = 0,
                  ratio: float = 1.0) -> int:
    """Estimated tokens the transcript can hold before the request itself overflows: the whole
    context minus the output reserve, in estimate units, minus the fixed overhead."""
    room = (context_tokens - _reserve(context_tokens, reserve_tokens)) / clamp_ratio(ratio)
    return max(int(room) - overhead_tokens, 0)


def history_budget(context_tokens: int, overhead_tokens: int = 0, reserve_tokens: int = 0,
                   ratio: float = 1.0) -> int:
    """Estimated tokens the transcript may use before compaction starts.

    Normally 75 % of the context minus the fixed per-request overhead (system prompt, tool
    schemas) — but never more than what is left once ``reserve_tokens`` (the provider's
    ``max_output_tokens``, which is sent as ``max_tokens`` and counts against the window) and a
    small safety margin are set aside. ``ratio`` (real tokens per estimated token, >= 1) scales
    everything for text the chars/3.5 estimate under-counts.

    On very small contexts the overhead alone can eat the budget, so there is a floor —
    otherwise every single step would trigger a (useless) summary call. The floor never reaches
    past :func:`history_limit`.
    """
    ratio = clamp_ratio(ratio)
    reserve = _reserve(context_tokens, reserve_tokens)
    safety = int(context_tokens * SAFETY_SHARE) if reserve else 0
    usable = min(context_tokens * COMPACT_AT, context_tokens - reserve - safety) / ratio
    floor = min(int(context_tokens * MIN_HISTORY_SHARE / ratio),
                history_limit(context_tokens, overhead_tokens, reserve_tokens, ratio))
    return max(int(usable) - overhead_tokens, floor, 500)


def needs_compaction(history: list[dict], context_tokens: int, overhead_tokens: int = 0,
                     reserve_tokens: int = 0, ratio: float = 1.0) -> bool:
    return estimate_tokens(history) > history_budget(context_tokens, overhead_tokens, reserve_tokens, ratio)


# -- last resort ------------------------------------------------------------------------------

def _clip_arguments(text: str, cap: int) -> str:
    """Oversized tool-call arguments cannot be cut mid-string (they must stay valid JSON)."""
    if len(text) <= cap:
        return text
    return json.dumps({"_omitted": "%d chars of arguments were dropped to fit the model's context window" % len(text)})


def _clipped_to(msg: dict, cap: int) -> dict:
    """``msg`` with every text body longer than ``cap`` chars cut down (same object if nothing was)."""
    out = msg
    content = msg.get("content")
    if isinstance(content, str) and len(content) > cap:
        out = _shorter(out, cap, HARD_CLIP_NOTE)
    reasoning = msg.get("reasoning_content")
    if isinstance(reasoning, str) and len(reasoning) > cap:
        out = dict(out, reasoning_content=clip_text(reasoning, cap, HARD_CLIP_NOTE))
    calls = msg.get("tool_calls")
    if isinstance(calls, list) and any(len(str((c.get("function") or {}).get("arguments") or "")) > cap for c in calls):
        out = dict(out, tool_calls=[
            dict(c, function=dict(c.get("function") or {},
                                  arguments=_clip_arguments(str((c.get("function") or {}).get("arguments") or ""), cap)))
            for c in calls])
    if out is not msg:
        out["_truncated"] = True
    return out


def hard_clip(messages: list[dict], budget_tokens: int) -> tuple[list[dict], bool]:
    """Cut the biggest message bodies — of any role, the newest user message included — until
    the transcript's estimate fits ``budget_tokens``.

    Used when clipping old tool output and summarising were not enough (typically: one enormous
    recent message). The largest bodies are cut first and to a common cap, so ordinary messages
    are untouched. Changed messages are copies marked ``_truncated``; unchanged ones are the
    same objects. Returns ``(messages, changed)``.
    """
    if estimate_tokens(messages) <= budget_tokens:
        return messages, False
    lo, hi = 200, max((message_chars(m) for m in messages), default=200)
    while lo < hi:                      # largest cap that fits (or 200 if nothing does)
        mid = (lo + hi + 1) // 2
        if estimate_tokens([_clipped_to(m, mid) for m in messages]) <= budget_tokens:
            lo = mid
        else:
            hi = mid - 1
    out = [_clipped_to(m, lo) for m in messages]
    return out, any(a is not b for a, b in zip(out, messages))


def truncated_count(messages: list[dict]) -> int:
    return sum(1 for m in messages if m.get("_truncated"))


async def compact(history: list[dict], context_tokens: int, summarize: Summarizer,
                  overhead_tokens: int = 0, force: bool = False, reserve_tokens: int = 0,
                  ratio: float = 1.0, hide: Callable[[dict], dict] | None = None) -> tuple[list[dict], str]:
    """Shrink ``history`` if it is over budget.

    ``overhead_tokens`` is what the system prompt and tool schemas cost on every request,
    ``reserve_tokens`` the room kept for the answer, ``ratio`` the calibration of the estimate
    (see :func:`history_budget`). ``summarize(messages) -> str`` performs one model call. ``hide``
    is what each message goes through before it is put into that request and cut.

    ``force`` is for when the provider has just rejected the request as too long, i.e. the
    estimate was wrong: compaction then runs regardless of the estimate and aims for half the
    usual budget, or half the transcript's current size if that is smaller.

    Returns ``(messages, action)`` with action ``"none"``, ``"clipped"`` (same messages, some
    replaced by shortened copies) or ``"summarized"`` (a summary message followed by the kept
    tail). Whenever the transcript would still not fit after that, the largest message bodies
    are cut (:func:`hard_clip`; those copies carry ``_truncated``), so the result of a forced
    call always fits its target. The result always passes :func:`sanitize` unchanged if the
    input did.
    """
    budget = history_budget(context_tokens, overhead_tokens, reserve_tokens, ratio)
    limit = history_limit(context_tokens, overhead_tokens, reserve_tokens, ratio)
    if force:
        # Whatever the estimate claims, the transcript as it stands was too long: at least halve it.
        budget = max(min(budget, estimate_tokens(history)) // 2, 250)
        limit = budget

    def over(messages: list[dict]) -> bool:
        return estimate_tokens(messages) > budget

    def last_resort(messages: list[dict], action: str) -> tuple[list[dict], str]:
        # Above ``limit`` the request cannot succeed at all; summarising had its chance.
        if estimate_tokens(messages) <= max(limit, 250):
            return messages, action
        cut, changed = hard_clip(messages, budget)
        return (cut, action if action != "none" else "clipped") if changed else (messages, action)

    if not force and not over(history):
        return history, "none"
    clipped, changed = clip_tool_results(history, keep_recent=0 if force else CLIP_KEEP_RECENT)
    action = "clipped" if changed else "none"
    if not over(clipped):
        return clipped, action
    split = choose_split(clipped, int(budget * KEEP_TAIL_SHARE))
    if split <= 0:
        return last_resort(clipped, action)
    head, tail = clipped[:split], clipped[split:]
    if len(head) == 1 and head[0].get("_summary"):
        return last_resort(clipped, action)     # nothing new to fold in
    try:
        shown = [hide(msg) for msg in head] if hide is not None else head
        text = (await summarize(summary_request(shown, context_tokens, ratio)) or "").strip()
    except Exception as exc:            # LLMError, timeouts… never let compaction kill a run
        if getattr(exc, "model_missing", False):
            raise                       # the run's own call would fail too: keep the transcript whole
        log.warning("summary request failed, using a mechanical digest: %s", exc)
        text = ""
    if not text:
        text = fallback_summary(head)
    # The kept tail may itself be too big (one enormous recent tool result): clip harder.
    result = [summary_message(text)] + tail
    if over(result):
        result = [result[0]] + clip_tool_results(tail, keep_recent=0)[0]
    if over(result):
        per = max(500, int(budget * 0.5 * CHARS_PER_TOKEN / max(1, len(tail))))
        result = [result[0]] + [
            _shorter(m, per) if isinstance(m.get("content"), str) and len(m["content"]) > per and m.get("role") == "tool" else m
            for m in result[1:]
        ]
    return last_resort(result, "summarized")[0], "summarized"
