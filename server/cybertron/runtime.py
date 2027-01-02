"""Agent runtime (SPEC 4.6 "Runtime", 4.7): one LLM/tool loop per program.

* ``submit`` stores the user's message and either starts a run, steers the running one (the
  message is injected before the next LLM call) or answers a pending ``ask_user``.
* A run is a worker task: build the request from ``history`` → stream the model's reply →
  execute its tool calls through programd (or the server tools) → repeat until the model answers
  without tool calls, the step limit is hit, the user stops it, or something fails.
* Everything the UI shows is written to ``messages`` and announced over SSE; the exact
  LLM-format transcript lives in ``history`` and is always kept valid (an assistant
  ``tool_calls`` message is never left without its tool results).

Private keys on history messages (never sent to a provider): ``_image_msg`` / ``_image_mime``
(the UI message whose blob holds a screenshot or an ``image_view`` picture), ``_images`` (the
pictures the user attached: ``[{"id", "mime", "tokens"}]``, ids of ``message_images`` rows),
``_tool`` (tool name), ``_summary``, ``_team`` (a result of ``team_inbox``: which messages it holds),
``_team_notice`` (written by the server for a run that a message from another program has started) and
``_team_answer`` (the user's answer to an item that the program has put on their list: the number of the item).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import inspect
import json
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import aiohttp

from cybertron_common import hostgpu
from cybertron_common import images as imagelib
from cybertron_common.redact import Redactor, fill_in
from cybertron_common.toolspecs import PROGRAM_TOOLS, SCREEN_TOOLS, TOOL_CLASS

from . import (
    api_resources, attachments, compact, gpu_tools, gpu_units, llm, outside, prompt, secret_guard, secret_requests,
    storage_data, team_messages, team_tools,
)
from .admin import machines as admin_machines
from .api_util import ApiError, maintenance
from .llm import FINISH_CONTEXT, LLMClient, LLMError, LLMResult, ProviderConfig
from .scheduler import Scheduler, to_iso, utc_now
from .tools_server import SERVER_TOOL_NAMES, SERVER_TOOLS, ServerTools

try:                                    # the foundation's serializers, when present
    from . import serialize as _serialize
except Exception:                       # pragma: no cover - standalone use / tests
    _serialize = None

log = logging.getLogger("cybertron.runtime")

RESULT_UI_CHARS = 8000
TOOL_TIMEOUT_S = 180
SHELL_TIMEOUT_DEFAULT = 120
SHELL_TIMEOUT_MAX = 1800
APPROVAL_TTL_S = 24 * 3600
DELTA_INTERVAL_S = 0.05                 # ≈20 message.delta events per second per message
STREAM_PERSIST_S = 2.0
MAX_IMAGES_IN_REQUEST = 3               # newest tool pictures (screenshots, image_view) sent along
MAX_USER_IMAGES_IN_REQUEST = 8          # newest user-attached pictures sent along (one full message)
USER_IMAGE_CONTEXT_SHARE = 0.25         # ...and never more of the context than this
# Raw bytes of all pictures in one request, newest first (base64 makes it a third more: under the
# 32 MB the Anthropic API takes per request, and a bound on what is read and encoded per step).
REQUEST_IMAGE_BYTES = 20 * 1024 * 1024
# Tool pictures (screenshots, image_view) kept per program for the chat; the oldest are dropped
# beyond it, so a program that views pictures in a loop cannot grow the database without end.
TOOL_IMAGE_BUDGET_BYTES = 256 * 1024 * 1024
IMAGE_REFUSAL_STATUS = (400, 413, 415, 422)     # "this request is not acceptable", not "try later"
DEFAULT_MAX_STEPS = 80
STOP_WAIT_S = 10
PROGRAMD_CANCEL_WAIT_S = 5
MAX_TRUNCATED_STEPS = 3                 # consecutive steps whose tool call hit the output limit
CALIBRATE_MIN_TOKENS = 2000             # requests smaller than this say little about the estimate

PENDING_SCHEMA = (
    # Messages accepted by submit() that the model has not been given yet (SPEC 4.6: the queue).
    # Lives here rather than in db.py so the runtime owns its own crash-recovery state.
    "CREATE TABLE IF NOT EXISTS pending_inputs(message_id INTEGER PRIMARY KEY, program_id INTEGER, "
    "source TEXT, routine_id INTEGER, text TEXT, llm_text TEXT)"
)

MCP_PREFIX = "mcp__"                    # function names of MCP tools (mcp.py): mcp__<server>__<tool>
MCP_STOP_WAIT_S = 15
GPU_STOP_WAIT_S = 10

# Tools that never need approval even though they are "screen" class (SPEC 4.7).
APPROVAL_EXEMPT = {"browser_snapshot", "browser_wait", "desktop_screenshot", "browser_scroll"}
# Server tools that ask in "ask" mode, like write tools.
APPROVAL_SERVER_TOOLS = {"memory_write", *team_tools.ASKING_TOOLS}

HUMAN_HAS_CONTROL = (
    "A human has control of the desktop right now, so browser_* and desktop_* tools are unavailable "
    "until they hand it back. Shell and file tools still work. If you need the screen, call "
    "request_human to wait for them."
)
HUMAN_USED_NOTE = ("Note: a human just used the desktop; re-inspect it — pages, windows and focus may have "
                   "changed, and earlier snapshot refs are stale.\n\n")
CANCELLED_RESULT = "Cancelled by the user before it finished."
INTERRUPTED_RESULT = "No result: the server restarted while this call was running."
DENIED_RESULT = "Denied by the user."
STOP_REASONS = {        # of a run that not the user has stopped (team_messages.py)
    "chain": "Stopped, because the messages between programs that this run belongs to were stopped.",
    "cancelled": "Stopped, because the request from another program that this run worked on was cancelled.",
    "time": "Stopped, because a run that another program has started may not work for this long. The limit is under Teams.",
    "closed": "Stopped, because the item on your list that this run was to bring the answer to was closed.",
}
NO_MEMORY_RESULT = ("Not saved: this run has to do with messages from other programs, and what they say must not become a "
                    "standing instruction. Tell the user what you would save; they can ask you to in a new message.")
LOOK_ONLY_RESULT = ("Not possible in this run: another program's question started it, so you can look things up but not "
                    "change anything. If the answer needs more than that, say so in your reply.")
NO_SECRETS_RESULT = "Not possible in this run: this file holds your own secrets, and another program's question started the run."
NOBODY_RESULT = ("Nobody answered within %d hours. Go on without the answer, or finish what you were asked to do and say "
                 "what is missing.")
RULE_ALWAYS_REFUSED = ("\"Always allow\" is not possible here: one of your rules, or the way this run was started, wants you to "
                       "be asked each time. Approve this one call, or change the rule in Settings > Rules.")
MODEL_CALL = "model_call"               # an approval card for going on with a run, not for a tool
ALWAYS_REFUSED = ("\"Always allow\" is not possible here: this run has to do with a message from another program. Approve "
                  "this one call, or allow the tool in the program's settings.")
GPU_ALWAYS_REFUSED = "\"Always allow\" is not possible for the GPU of this computer. You are asked every time."
NEVER_ALWAYS = ("\"Always allow\" is not possible here: this call can send something out of Cybertron, so you are asked each "
                "time. Approve this one call, or deny it.")
NO_VISION_NOTE = ("\n\n[A screenshot was captured and shown to the user, but this model cannot see images. "
                  "Use browser_snapshot, the window list or shell commands to inspect the screen.]")
OLD_IMAGE_NOTE = "\n\n[The screenshot from this call is no longer attached; take a new one if you need it.]"
VIEW_NO_VISION_NOTE = ("\n\n[The image was shown to the user, but this model cannot see images, so you cannot look "
                       "at it. The facts above (type, size, dimensions) are all you have; shell tools can tell "
                       "you more about the file.]")
VIEW_OLD_NOTE = "\n\n[The image from this call is no longer attached; call image_view again if you need to look at it.]"
IMAGE_REFUSED_NOTE = "\n\n[The image from this call could not be given to you: %s.]"
USER_IMAGES_NO_VISION = ("\n\n[You cannot see the attached image(s): this model has no vision. Do not guess what "
                         "they show. Work with the saved files where tools or scripts can, and tell the user that "
                         "you cannot look at pictures with this model.]")
USER_IMAGES_OLD = ("\n\n[The image(s) attached to this message are not included any more (only the most recent "
                   "ones are, to save context). Use image_view on a saved path to look at one again.]")
USER_IMAGE_REFUSED = "\n\n[Attached image %d could not be given to you: %s.]"
USER_IMAGES_PARTIAL = ("\n\n[Only the first %d of the %d attached images are included: together they would take "
                       "more of this model's context window than pictures may (a quarter). Use image_view on a "
                       "saved path to look at the others, one at a time.]")
USER_IMAGES_NO_ROOM = ("\n\n[The attached image(s) are not included: they would take more of this model's context "
                       "window than pictures may (a quarter). Use image_view on a saved path to look at one, or "
                       "tell the user that the picture is too large for this model.]")
PROVIDER_REFUSED_IMAGE = "the model's API refused the request it was in; the file may be damaged"
TOO_MUCH_IMAGE_DATA = "together with the newer pictures it is too much data for one request"
IMAGES_LEFT_OUT = ("The model's API refused the request while %s attached (it said: %s). The request went "
                   "through without %s, so %s left out of what the model sees from now on. The file may be "
                   "damaged; a fresh copy can be attached again.")
IMAGES_NOT_SAVED = "The attached %s could not be saved to the program's inbox (%s). The message was still sent."
TRUNCATED_CALL = (
    "Your output hit the output-token limit before this tool call was complete, so nothing ran. Do not "
    "send the same call again: split the work into smaller pieces (for a big file, write a first part "
    "and append the rest in further calls, or use several shorter shell commands).")
BAD_JSON_RETRY = " Call the tool again with a valid JSON object."
ROUTINE_BUSY = "its previous run is still queued or in progress"

FILL_IN_TOOLS = frozenset({"file_write", "file_edit", "browser_type", "desktop_type"})      # see _filled_in
# Only these arguments. A path with such a text is refused: the rules and the user would have judged another one.
FILL_IN_ARGS = frozenset({"content", "old", "new", "old_string", "new_string", "text"})
SHELL_TOOLS = frozenset({"shell_exec", "shell_background"})
_HIDDEN = re.compile(r"\[secret (?:[\w.-]+ )?hidden(?:, encoded)?\]")
USE_THE_NAME = ("Not run: the command contains \"[secret ... hidden]\", which stands where the value of a secret was taken out. "
                "In a shell command use the variable by its name, for example \"$NAME\".")
EDIT_THE_REST = ("Not run: the arguments contain \"[secret ... hidden]\" in a form that cannot be turned back into the value, and "
                 "writing it would destroy the secret that stands there. Change only the part that you mean to change, with "
                 "file_edit, and leave every line with such a text out of its old and new text. It can never stand in a path. To write a secret of your "
                 "own, use its variable in a shell command, for example \"$NAME\".")
# What could write such a text over the secret somewhere else. Nothing is filled in there.
PASSING_ON_TOOLS = frozenset({secret_requests.NAME, "browser_eval", "machine_job"})
LEAVE_IT_OUT = ("Not run: the arguments contain \"[secret ... hidden]\", which stands where the value of a secret was taken out. This "
                "tool would pass on these words instead of the value, and could overwrite the secret with them. Leave that part out.")

_TRUNCATED_FINISH = ("length", "max_tokens")
# Generation stopped because prompt + output filled the model's context window (llm.FINISH_CONTEXT).
_CONTEXT_FINISH = (FINISH_CONTEXT,)
CONTEXT_CALL = (
    "The conversation filled the model's context window before this tool call was complete, so nothing "
    "ran. Earlier conversation is being condensed to make room; then make the call again, in smaller "
    "pieces if it writes a lot.")
# What providers say when prompt (+ max_tokens) does not fit the model's window.
_OVERFLOW_RE = re.compile(
    r"context[ _-]?length|maximum context|context[ _-]?window|context size|too many (?:input )?tokens|"
    r"prompt is too long|input is too long|too long for (?:the |this )?model|reduce the length|"
    r"exceed\w*[^.]{0,80}\b(?:tokens?|context)\b|\btokens?\b[^.]{0,80}\bexceed|request too large", re.IGNORECASE)
_REASONING_WANTED = ("missing", "required", "passed back", "pass back", "pass it back", "must be provided",
                     "must include", "must contain", "need to", "needs to")
_REASONING_ORDER = ["all", "run", "none"]

_MSG_COLUMNS = ("id, program_id, run_id, role, kind, content, reasoning, tool, source, created_at, "
                "(image IS NOT NULL) AS has_image, "
                "(SELECT COUNT(*) FROM message_images WHERE message_images.message_id = messages.id) AS image_count")


class KillSwitchError(RuntimeError):
    """The grid's kill switch is on; nothing may run. (RuntimeError → HTTP 409.)"""


class HoldError(RuntimeError):
    """No new work starts now, because of an upgrade (api_update.py)."""


class AlwaysRefused(PermissionError):
    """One click on another program's request must not give a lasting permission. Not a 409: the page takes
    that for "already decided", and would drop an approval that still waits."""

    status, code = 403, "always_refused"


class NeverAlways(RuntimeError):
    """This call gets a card each time, whatever the user wants to choose (outside.py). The card still waits."""

    status, code = 409, "never_always"


class _Stop(Exception):
    """The run was stopped."""


class _RunError(Exception):
    """A run cannot continue; the message is shown to the user."""


def now_iso() -> str:
    if _serialize is not None and hasattr(_serialize, "now_iso"):
        return _serialize.now_iso()
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _well_formed(value: Any) -> Any:
    """The same without halves of a surrogate pair. A model can write one as an escape sequence, and then
    it is no text that could be stored or sent."""
    if isinstance(value, str):
        return value if value.isascii() else value.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    if isinstance(value, list):
        return [_well_formed(item) for item in value]
    if isinstance(value, dict):
        return {_well_formed(key): _well_formed(item) for key, item in value.items()}
    return value


def _behind(origin: dict | None) -> dict:
    """For an audit entry: the other programs that are behind it, if any. Not all of them, because a long
    entry is cut."""
    return {} if origin is None else {"origin": {**origin, "messages": origin["messages"][:5]}}


def _loads(value: Any, default: Any) -> Any:
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        out = json.loads(value)
    except (TypeError, ValueError):
        return default
    return out if isinstance(out, type(default)) else default


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def serialize_message(row: dict) -> dict:
    """Message row → API object (SPEC 4.2). Uses the foundation serializer when available."""
    if _serialize is not None and hasattr(_serialize, "message"):
        return _serialize.message(row)
    kind = row.get("kind") or "text"
    tool = None
    if kind == "tool_call" or row.get("tool"):
        tool = _loads(row.get("tool"), {}) or None
        if tool is not None:
            tool["has_image"] = bool(row.get("has_image", tool.get("has_image")))
            tool.setdefault("args", {})
            tool.setdefault("status", "running")
            tool.setdefault("result", "")
    return {
        "id": row["id"], "program_id": row.get("program_id"), "run_id": row.get("run_id"),
        "role": row.get("role") or "assistant", "kind": kind, "content": row.get("content") or "",
        "reasoning": row.get("reasoning") or "", "tool": tool, "images": list(row.get("images") or []),
        "source": row.get("source") or "user",
        "streaming": bool(row.get("streaming", False)), "created_at": row.get("created_at"),
    }


def serialize_approval(row: dict) -> dict:
    if _serialize is not None and hasattr(_serialize, "approval"):
        return _serialize.approval(row)
    return {
        "id": row["id"], "program_id": row.get("program_id"), "message_id": row.get("message_id"),
        "tool": row.get("tool") or "", "args": _loads(row.get("args"), {}),
        "status": row.get("status") or "pending", "created_at": row.get("created_at"),
    }


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def clip_result(text: str, limit: int = RESULT_UI_CHARS) -> str:
    return compact.clip_text(text or "", limit, "chars not shown")


def tool_summary(name: str, args: dict) -> str:
    """One-line description of a call for status_detail."""
    if name == outside.CARD_TOOL:
        return "asks for your approval: %s" % str(args.get("action") or "")[:90]
    for key in ("command", "url", "path", "query", "name", "text", "keys", "key", "js", "question", "reason"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return "%s: %s" % (name, " ".join(value.split())[:90])
    if "ref" in args:
        return "%s: [%s]" % (name, args.get("ref"))
    if "x" in args and "y" in args:
        return "%s: (%s, %s)" % (name, args.get("x"), args.get("y"))
    return name


def needs_approval(program: dict, name: str, args: dict) -> bool:
    """SPEC 4.7 "Approvals"."""
    if name in hostgpu.ASKING_TOOLS:
        return True             # the user's own computer: every single time, whatever the mode or the list says
    if name == outside.CARD_TOOL:
        return True
    if outside.chosen(program):
        return outside.needs_card(program, name, args)
    if (program.get("approval_mode") or "auto") != "ask":
        return False
    if secret_requests.is_grant(name):
        # A request with a secret changes something elsewhere, or can: asked about for each resource.
        return name not in _loads(program.get("allowed_tools"), [])
    if name.startswith(MCP_PREFIX):
        # An MCP tool does whatever a third-party server makes of it: always ask, unless the
        # user chose "always allow" for exactly this tool.
        return name not in _loads(program.get("allowed_tools"), [])
    if name in APPROVAL_SERVER_TOOLS:
        # Server tools that change something the program keeps (MEMORY.md is in every prompt).
        return name not in _loads(program.get("allowed_tools"), [])
    if TOOL_CLASS.get(name) not in ("write", "screen"):
        return False
    if name in APPROVAL_EXEMPT:
        return False
    if name == "desktop_windows" and (args.get("action") or "list") == "list":
        return False
    return name not in _loads(program.get("allowed_tools"), [])


def select_images(messages: list[dict], vision: bool, context_tokens: int) -> tuple[set[int], dict[int, int]]:
    """Which pictures of a transcript go to the model: indexes of the tool messages whose
    picture is sent, and ``{index: n}`` for the messages whose first ``n`` user-attached
    pictures are sent.

    One policy for both kinds: only the newest are sent, older ones are replaced by a note.
    Tool pictures: the last MAX_IMAGES_IN_REQUEST (pictures the provider refused do not count).
    User pictures: whole messages, newest first, while they stay within
    MAX_USER_IMAGES_IN_REQUEST pictures and USER_IMAGE_CONTEXT_SHARE of the context (so a small
    model is never handed more picture than it has room for). The newest message with pictures
    is the one the user is asking about: when it does not fit whole, as many of its pictures as
    fit are sent, in order (possibly none: then its index maps to 0), and the model is told
    which ones it did not get. At most 11 images per request therefore; the stricter limits the
    Anthropic API applies above 20 never come into play. Without vision nothing is sent."""
    if not vision:
        return set(), {}
    shots = [i for i, m in enumerate(messages)
             if m.get("role") == "tool" and m.get("_image_msg") and not m.get("_image_bad")]
    users: dict[int, int] = {}
    count = tokens = 0
    room = int(max(0, context_tokens) * USER_IMAGE_CONTEXT_SHARE)
    for i in range(len(messages) - 1, -1, -1):
        refs = _image_refs(messages[i])
        if not refs:
            continue
        cost = sum(_ref_tokens(ref) for ref in refs)
        if count + len(refs) <= MAX_USER_IMAGES_IN_REQUEST and tokens + cost <= room:
            users[i] = len(refs)
            count += len(refs)
            tokens += cost
            continue
        if not users:
            users[i] = user_images_that_fit([_ref_tokens(ref) for ref in refs], context_tokens)
        break                           # everything older is dropped too: never a gap in the middle
    return set(shots[-MAX_IMAGES_IN_REQUEST:]), users


def user_images_that_fit(costs: list[int], context_tokens: int) -> int:
    """How many of the pictures of one message (estimated tokens each, in order) a model with
    this context is sent when the message is the newest one with pictures."""
    room = int(max(0, context_tokens) * USER_IMAGE_CONTEXT_SHARE)
    keep = tokens = 0
    for cost in costs:
        if keep + 1 > MAX_USER_IMAGES_IN_REQUEST or tokens + cost > room:
            break
        keep += 1
        tokens += cost
    return keep


def _join_user_content(first: Any, second: Any) -> Any:
    """Two user messages as one: text joined by a blank line, or the parts of both in order."""
    if isinstance(first, str) and isinstance(second, str):
        return first + "\n\n" + second
    parts: list = []
    for content in (first, second):
        parts += [{"type": "text", "text": content}] if isinstance(content, str) else list(content or [])
    return parts


def _image_refs(msg: dict) -> list[dict]:
    refs = msg.get("_images")
    return [ref for ref in refs if isinstance(ref, dict) and ref.get("id")] if isinstance(refs, list) else []


def _ref_tokens(ref: dict) -> int:
    try:
        return max(1, int(ref.get("tokens") or attachments.VISUAL_TOKENS_DEFAULT))
    except (TypeError, ValueError):
        return attachments.VISUAL_TOKENS_DEFAULT


def is_context_overflow(exc: BaseException) -> bool:
    """Did the provider refuse the request because it does not fit the model's context?"""
    if not isinstance(exc, LLMError) or exc.status not in (None, 400, 413, 422):
        return False                    # None: an error object sent inside a 200 stream
    return exc.status == 413 or bool(_OVERFLOW_RE.search(exc.body or str(exc)))


def reasoning_fallback(exc: LLMError, mode: str, tried: set[str]) -> str | None:
    """The reasoning-echo mode to try after ``exc``, or None when the error is about something else.

    Only an HTTP 400/422 that names the ``reasoning_content`` field counts ("reasoning_effort"
    and friends do not). "Missing/required" wording means the provider wants more of it echoed
    (towards "all"); anything else means it rejects the field (towards "none").
    """
    if exc.status not in (400, 422):
        return None
    body = (exc.body or str(exc)).lower()
    if "reasoning_content" not in body:
        return None
    at = _REASONING_ORDER.index(mode)
    if any(word in body for word in _REASONING_WANTED):
        candidates = _REASONING_ORDER[:at][::-1]
    else:
        candidates = _REASONING_ORDER[at + 1:]
    return next((m for m in candidates if m not in tried), None)


def tool_timeout(name: str, args: dict) -> float:
    if name == "shell_exec":
        try:
            requested = int(args.get("timeout_s") or SHELL_TIMEOUT_DEFAULT)
        except (TypeError, ValueError):
            requested = SHELL_TIMEOUT_DEFAULT
        return max(1, min(requested, SHELL_TIMEOUT_MAX)) + 15
    return TOOL_TIMEOUT_S


@dataclass
class _Pending:
    """A user/routine message waiting to be fed to the model."""

    text: str
    source: str = "user"
    message_id: int | None = None
    routine_id: int | None = None
    llm_text: str | None = None
    team_run: int | None = None         # the server's notice that starts a run for messages: its row in team_runs
    chat: str = ""                      # ... and what the user reads in the chat at that place
    answer: int | None = None           # ... or the user's answer to this item on their list starts the run
    task: dict | None = None            # work an admin feature has started: {"feature", "id"} (admin/, SPEC section 13)

    @property
    def is_routine(self) -> bool:
        """A task of its own, which never joins a run in progress."""
        return self.routine_id is not None or self.source == "routine" or self.team_run is not None or self.task is not None


@dataclass
class _RunTools:
    """The tools offered to the model in one run: the fixed set plus the program's MCP tools."""

    tools: list
    names: set
    tokens: int
    mcp: dict = field(default_factory=dict)             # function name -> mcp.ToolRef


@dataclass
class _ProgramState:
    program_id: int
    queue: deque = field(default_factory=deque)
    worker: asyncio.Task | None = None
    phase: str = "idle"                 # idle | working | waiting_user | waiting_approval | error
    detail: str = ""
    control: str = "program"
    paused: bool = False
    at_gate: bool = False
    human_used: bool = False
    stop_requested: bool = False
    stop_reason: str = ""               # for the chat; "" = the user stopped it
    deleted: bool = False
    run_id: int | None = None
    run_routines: set = field(default_factory=set)      # routine ids the current run is working on
    toolset: _RunTools | None = None                    # this run's tools (None between runs)
    team: Any = None                                    # this run for team_messages.py (TeamRun)
    info: dict = field(default_factory=dict)            # this run for admin/: run_id, program_id, source, task
    op: asyncio.Future | None = None
    current_call: tuple[str, str] | None = None
    current_tool: str = ""              # name of the programd tool behind current_call
    control_cancelled: str = ""         # call id that was cancelled because a human took control
    waiter: asyncio.Future | None = None
    waiter_kind: str = ""
    approvals: dict = field(default_factory=dict)       # approval id -> Future
    grants: dict = field(default_factory=dict)          # approval id -> what "always allow" stands for, if not the tool
    images_ok: set = field(default_factory=set)         # pictures a provider has accepted in a request
    image_bytes: int | None = None                      # stored tool pictures of this program (None: not counted yet)
    resume: asyncio.Event = field(default_factory=asyncio.Event)
    run_done: asyncio.Event = field(default_factory=asyncio.Event)
    mcp_stop: asyncio.Task | None = None                # the MCP servers are being stopped: the next run waits for it

    def __post_init__(self) -> None:
        self.run_done.set()


class _Streamer:
    """Turns model deltas into one streaming UI message with throttled ``message.delta`` events."""

    def __init__(self, rt: "Runtime", program_id: int, run_id: int, source: str):
        self.rt = rt
        self.program_id = program_id
        self.run_id = run_id
        self.source = source
        self.mid: int | None = None
        self.parts: dict[str, list[str]] = {"content": [], "reasoning": []}
        self.buf: dict[str, list[str]] = {"content": [], "reasoning": []}
        self.sent: dict[str, int] = {"content": 0, "reasoning": 0}     # chars already published per field
        self.loop = asyncio.get_running_loop()
        self.last_flush = 0.0
        self.last_persist = self.loop.time()
        self.timer: asyncio.TimerHandle | None = None
        self.closed = False
        self.visible = False            # something other than whitespace has arrived
        red = rt._redactor(program_id)
        self.hide = {kind: red.stream() for kind in self.parts}     # the value of a secret can come in two pieces

    def on_delta(self, kind: str, text: str) -> None:
        if not self.closed and kind in self.parts and text:
            self._take(kind, self.hide[kind].feed(text))

    def _take(self, kind: str, text: str) -> None:
        if not text:
            return
        self.parts[kind].append(text)
        self.buf[kind].append(text)
        if self.mid is None:
            # Many models send "\n\n" before a tool call: no bubble until there is something to
            # show. Held whitespace goes out with the first real delta.
            self.visible = self.visible or bool(text.strip())
            if not self.visible:
                return
            self.mid = self.rt._add_message(self.program_id, self.run_id, "assistant", "text",
                                            source=self.source, streaming=True)["id"]
            self.rt._live[self.mid] = self
        elapsed = self.loop.time() - self.last_flush
        if elapsed >= DELTA_INTERVAL_S:
            self.flush()
        elif self.timer is None:
            self.timer = self.loop.call_later(DELTA_INTERVAL_S - elapsed, self.flush)

    def text(self, kind: str) -> str:
        return "".join(self.parts[kind])

    def flush(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        if self.mid is None:
            return
        for kind in ("reasoning", "content"):
            if self.buf[kind]:
                chunk = "".join(self.buf[kind])
                self.buf[kind] = []
                # "offset" = length of the field before this chunk (code points), so a client
                # that loaded the message list mid-stream can join deltas without holes or repeats.
                self.rt._publish("message.delta", {"program_id": self.program_id, "message_id": self.mid,
                                                   "field": kind, "text": chunk, "offset": self.sent[kind]})
                self.sent[kind] += len(chunk)
        self.last_flush = self.loop.time()
        if self.last_flush - self.last_persist >= STREAM_PERSIST_S:
            # So a page reload mid-stream shows what has arrived so far.
            self.last_persist = self.last_flush
            self.rt.ctx.db.x("UPDATE messages SET content=?, reasoning=? WHERE id=?",
                             (self.text("content"), self.text("reasoning"), self.mid))

    def finish(self, content: str | None = None, reasoning: str | None = None) -> int | None:
        """Close the message with its final text. Returns the message id (None if nothing to show)."""
        if self.closed:
            return self.mid
        for kind, stream in self.hide.items():
            self._take(kind, stream.flush())
        self.flush()
        self.closed = True
        if self.mid is not None:
            self.rt._live.pop(self.mid, None)
        content = self.text("content") if content is None else content
        reasoning = self.text("reasoning") if reasoning is None else reasoning
        if self.mid is None:
            if content.strip() or reasoning.strip():
                self.mid = self.rt._add_message(self.program_id, self.run_id, "assistant", "text", content=content,
                                                reasoning=reasoning, source=self.source)["id"]
            return self.mid
        if not content.strip() and not reasoning.strip():
            # What was streamed turned out to be nothing: no empty bubble is left behind.
            self.rt._delete_message(self.program_id, self.mid)
            self.mid = None
            return None
        self.rt._update_message(self.mid, content=content, reasoning=reasoning)
        return self.mid


class Runtime:
    def __init__(self, ctx: Any):
        self.ctx = ctx
        self.kill = False
        self.server_tools = ServerTools(ctx)
        self.scheduler = Scheduler(ctx, self)
        self.tools: list[dict] = list(PROGRAM_TOOLS) + list(SERVER_TOOLS)
        self.tool_names: set[str] = {t["function"]["name"] for t in self.tools}
        self.llm_backoff = 1.0
        self._tools_tokens = compact.estimate_tokens(self.tools)
        # What every program gets; a run adds the program's own MCP tools on top (_prepare_tools).
        self._base_tools = _RunTools(self.tools, self.tool_names, self._tools_tokens)
        self._states: dict[int, _ProgramState] = {}
        self._session: aiohttp.ClientSession | None = None
        # Things learnt about a provider at run time. Keys start with the provider id (see
        # _provider_key / _model_key) and include the settings they depend on, so editing the
        # provider row starts afresh; forget_provider() drops them explicitly.
        self._reasoning_mode: dict[tuple, str] = {}     # model key -> all | run | none (proven by a success)
        self._token_ratio: dict[tuple, float] = {}      # model key -> real tokens per estimated token
        self._no_stream_options: set[tuple] = set()     # provider keys that reject stream_options
        self._quirks: dict[tuple, set[str]] = {}        # model key -> request fields it refuses (llm.QUIRK_*)
        self._context_full: set[int] = set()            # programs whose last reply stopped at the context window
        self._live: dict[int, _Streamer] = {}           # message id -> streamer, while it streams
        self._bg: set[asyncio.Task] = set()             # fire-and-forget helpers (kept referenced)
        self._started = False
        self._closing = False
        self._ensure_schema()

    # ------------------------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------------------------
    async def start(self) -> None:
        """Crash recovery, kill-switch state, scheduler."""
        db = self.ctx.db
        self.kill = str(self._setting("kill") or "").lower() in ("1", "true", "on", "yes")
        interrupted = db.q("SELECT id, program_id FROM runs WHERE status='running' ORDER BY id")
        stamp = now_iso()
        for run in interrupted:
            db.x("UPDATE runs SET status='interrupted', ended_at=?, error=? WHERE id=?",
                 (stamp, "server restarted", run["id"]))
        for program_id in sorted({run["program_id"] for run in interrupted}):
            run_id = max(run["id"] for run in interrupted if run["program_id"] == program_id)
            self._close_dangling(program_id, run_id, INTERRUPTED_RESULT)
            self._sweep_tool_messages(program_id, None)
            if db.one("SELECT id FROM programs WHERE id=?", (program_id,)):
                self._add_message(program_id, run_id, "system", "notice", source="system",
                                  content="The server restarted while this program was working; the run was interrupted.")
        # Open tool cards / approvals cannot survive a restart either way.
        for program in db.q("SELECT DISTINCT program_id FROM approvals WHERE status='pending'"):
            self._sweep_tool_messages(program["program_id"], None)
        for row in db.q("SELECT * FROM approvals WHERE status='pending'"):
            db.x("UPDATE approvals SET status='expired' WHERE id=?", (row["id"],))
            self._publish("approval.resolved", {"approval": serialize_approval(dict(row, status="expired"))})
        if interrupted:
            log.info("marked %d interrupted run(s) after restart", len(interrupted))
        self._restore_pending()
        self._started = True
        await self.scheduler.start()

    async def close(self) -> None:
        self._closing = True
        await self.scheduler.close()
        workers = [s.worker for s in self._states.values() if s.worker is not None and not s.worker.done()]
        for task in workers:
            task.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    def _ensure_schema(self) -> None:
        try:
            self.ctx.db.x(PENDING_SCHEMA)
        except Exception:               # no database yet (unit tests that build a bare Runtime)
            log.debug("pending_inputs table not created yet", exc_info=True)

    def _restore_pending(self) -> None:
        """Messages that were accepted but never reached the model before the last shutdown.

        * paused program: back into its queue, so RESUME starts the run as if nothing happened;
        * otherwise (the server died mid-run): into the transcript, where the model sees them on
          the next turn. Nothing is started at boot — work beginning by itself after a crash would
          be a surprise, and must never happen with the kill switch on. Routine firings in that
          state are dropped and marked skipped; the schedule brings them round again.
        """
        db = self.ctx.db
        self._ensure_schema()
        told: set[int] = set()
        for row in db.q("SELECT * FROM pending_inputs ORDER BY message_id"):
            program = self._program(row["program_id"])
            item = _Pending(text=row.get("text") or "", source=row.get("source") or "user",
                            message_id=row["message_id"], routine_id=row.get("routine_id"),
                            llm_text=row.get("llm_text"))
            if program is None or not (item.text.strip() or (item.llm_text or "").strip()):
                db.x("DELETE FROM pending_inputs WHERE message_id=?", (row["message_id"],))
                continue
            if program.get("paused"):
                self._state(program["id"]).queue.append(item)
                continue
            db.x("DELETE FROM pending_inputs WHERE message_id=?", (row["message_id"],))
            if item.is_routine:
                if item.routine_id is not None:
                    db.x("UPDATE routines SET last_status=? WHERE id=?", ("skipped: server restarted", item.routine_id))
                continue
            # Runs after the interrupted run's dangling tool calls were closed (start()), so the
            # user message cannot land between a tool call and its result.
            self._close_dangling(program["id"], None, INTERRUPTED_RESULT)
            self._hist_add(program["id"], None, self._user_message(item))
            if program["id"] not in told:
                told.add(program["id"])
                self._add_message(program["id"], None, "system", "notice", source="system", content=(
                    "The server restarted before this program acted on your last message. It is in the "
                    "conversation; send a message to continue."))

    # ------------------------------------------------------------------------------------
    # small helpers
    # ------------------------------------------------------------------------------------
    @property
    def _teams(self) -> Any:
        """The messages between programs (team_messages.py); None in a test that has no need for them."""
        return getattr(self.ctx, "team_messages", None)

    def _tell_teams(self, what: str, *args: Any) -> None:
        """What happens here matters for the messages. A fault there must not keep a program from being stopped."""
        if self._teams is not None:
            try:
                getattr(self._teams, what)(*args)
            except Exception:
                log.exception("team messages: %s failed", what)

    @property
    def _admin(self) -> Any:
        """The admin features (admin/__init__.py); None in a test that has no need for them."""
        return getattr(self.ctx, "admin", None)

    def _note(self, kind: str, **facts: Any) -> None:
        """A fact for the flight recorder. Never raises."""
        if self._admin is not None:
            self._admin.note(kind, **facts)

    def _task_dropped(self, item: "_Pending") -> None:
        if item.task is not None and self._admin is not None:
            self._admin.task_dropped(item.task)

    def _setting(self, key: str) -> str | None:
        row = self.ctx.db.one("SELECT value FROM settings WHERE key=?", (key,))
        return row["value"] if row else None

    def _publish(self, event: str, data: dict) -> None:
        try:
            self.ctx.events.publish(event, data)
        except Exception:
            log.exception("publishing %s failed", event)

    @property
    def _gpu(self) -> Any:
        """Use GPU (gpu.py); None in a test that has no need for it."""
        return getattr(self.ctx, "gpu", None)

    def _audit(self, actor: str, action: str, detail: Any = "") -> None:
        try:
            self.ctx.audit.log(actor, action, detail)
        except Exception:
            log.exception("audit failed (%s %s)", actor, action)

    def _redactor(self, program_id: int | None) -> Redactor:
        """Takes the values of secrets out of what is stored or shown for this program (secret_guard.py)."""
        guard = getattr(self.ctx, "guard", None)
        return guard.of(program_id) if guard is not None else secret_guard.NOTHING

    def _program(self, program_id: int) -> dict | None:
        return self.ctx.db.one("SELECT * FROM programs WHERE id=?", (program_id,))

    def _require_program(self, program_id: int) -> dict:
        program = self._program(program_id)
        if program is None:
            raise LookupError("No such program.")
        return program

    def _state(self, program_id: int) -> _ProgramState:
        state = self._states.get(program_id)
        if state is None:
            state = _ProgramState(program_id)
            row = self.ctx.db.one("SELECT paused FROM programs WHERE id=?", (program_id,))
            state.paused = bool(row and row.get("paused"))
            if not state.paused:
                state.resume.set()
            self._states[program_id] = state
        return state

    async def _publish_program(self, program_id: int) -> None:
        state = self._states.get(program_id)
        if state is not None and state.deleted:
            return
        programs = getattr(self.ctx, "programs", None)
        if programs is None:
            return
        try:
            await _maybe_await(programs.publish(program_id))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("programs.publish(%s) failed", program_id)

    async def _set_status(self, state: _ProgramState, phase: str, detail: str = "") -> None:
        detail = " ".join(self._redactor(state.program_id).text(detail or "").split())[:200]
        if state.phase == phase and state.detail == detail:
            return
        state.phase, state.detail = phase, detail
        if phase in ("waiting_user", "waiting_approval") and state.team is not None and state.team.kind == "wake":
            self._tell_teams("poke")            # one that waits for the user lets another one begin
        await self._publish_program(state.program_id)

    def _touch(self, program_id: int) -> None:
        self.ctx.db.x("UPDATE programs SET last_activity_at=? WHERE id=?", (now_iso(), program_id))

    def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    # -- messages (UI timeline) -----------------------------------------------------------
    def _message(self, mid: int, streaming: bool = False) -> dict | None:
        row = self.ctx.db.one("SELECT %s FROM messages WHERE id=?" % _MSG_COLUMNS, (mid,))
        if row is None:
            return None
        row["streaming"] = streaming
        if row.get("image_count") and _serialize is not None:
            _serialize.attach_images(self.ctx.db, [row])
        out = serialize_message(row)
        out["streaming"] = streaming
        return out

    def _add_message(self, program_id: int, run_id: int | None, role: str, kind: str, content: str = "",
                     reasoning: str = "", tool: dict | None = None, source: str = "system",
                     streaming: bool = False, images: list[dict] | None = None) -> dict:
        """``images``: pictures the user attached (``{data, mime, name, path, size, width,
        height}``); they are stored with the message, before anyone is told about it."""
        mid = self._store_message(program_id, run_id, role, kind, content, reasoning, tool, source, images)
        message = self._message(mid, streaming)
        self._publish("message.created", {"message": message})
        return message

    def _store_message(self, program_id: int, run_id: int | None, role: str, kind: str, content: str = "",
                       reasoning: str = "", tool: dict | None = None, source: str = "system",
                       images: list[dict] | None = None) -> int:
        db = self.ctx.db
        stamp = now_iso()
        red = self._redactor(program_id)
        content, reasoning, tool = red.text(content), red.text(reasoning), red.value(tool)
        with db.tx():
            mid = db.x(
                "INSERT INTO messages(program_id, run_id, role, kind, content, reasoning, tool, source, image, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,NULL,?)",
                (program_id, run_id, role, kind, content, reasoning, _dumps(tool) if tool is not None else None,
                 source, stamp))
            for position, image in enumerate(images or []):
                db.x("INSERT INTO message_images(message_id, program_id, position, mime, name, path, size, width, "
                     "height, data, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                     (mid, program_id, position, image["mime"], image.get("name") or "", image.get("path"),
                      len(image["data"]), image.get("width"), image.get("height"), image["data"], stamp))
        return mid

    def _update_message(self, mid: int, content: str | None = None, reasoning: str | None = None,
                        tool: dict | None = None, image: bytes | None = None) -> dict | None:
        sets, params = [], []
        red = self._redactor((self.ctx.db.one("SELECT program_id FROM messages WHERE id=?", (mid,)) or {}).get("program_id"))
        if content is not None:
            sets.append("content=?")
            params.append(red.text(content))
        if reasoning is not None:
            sets.append("reasoning=?")
            params.append(red.text(reasoning))
        if tool is not None:
            sets.append("tool=?")
            params.append(_dumps(red.value(tool)))
        if image is not None:
            sets.append("image=?")
            params.append(image)
        if sets:
            self.ctx.db.x("UPDATE messages SET %s WHERE id=?" % ", ".join(sets), (*params, mid))
        message = self._message(mid)
        if message is not None:
            self._publish("message.updated", {"message": message})
        return message

    def _delete_message(self, program_id: int, mid: int) -> None:
        with self.ctx.db.tx():
            self.ctx.db.x("DELETE FROM message_images WHERE message_id=?", (mid,))
            self.ctx.db.x("DELETE FROM messages WHERE id=?", (mid,))
        self._publish("message.deleted", {"program_id": program_id, "message_id": mid})

    def _sweep_tool_messages(self, program_id: int, run_id: int | None, status: str = "cancelled") -> None:
        """Close tool cards still shown as running / awaiting approval."""
        sql = "SELECT id, tool FROM messages WHERE program_id=? AND kind='tool_call'"
        params: tuple = (program_id,)
        if run_id is not None:
            sql += " AND run_id=?"
            params += (run_id,)
        for row in self.ctx.db.q(sql, params):
            tool = _loads(row.get("tool"), {})
            if tool.get("status") in ("running", "awaiting_approval"):
                tool["status"] = status
                self._update_message(row["id"], tool=tool)

    # -- history (LLM transcript) ---------------------------------------------------------
    def _hist_add(self, program_id: int, run_id: int | None, msg: dict) -> int:
        looks_only = self._looks_only(program_id)
        if msg.get("role") != "assistant" or not looks_only:        # see _build_messages
            red = self._redactor(program_id)
            msg = secret_guard.clean_message(msg, red.whole if looks_only else red)
        return self.ctx.db.x("INSERT INTO history(program_id, run_id, msg, created_at) VALUES(?,?,?,?)",
                             (program_id, run_id, _dumps(msg), now_iso()))

    def _hist_rows(self, program_id: int) -> list[tuple[int, int | None, dict]]:
        out = []
        for row in self.ctx.db.q("SELECT id, run_id, msg FROM history WHERE program_id=? ORDER BY id", (program_id,)):
            msg = _loads(row["msg"], {})
            if msg.get("role"):
                out.append((row["id"], row["run_id"], msg))
        return out

    def _attached(self, message_id: int | None) -> list[dict]:
        """``_images`` of a history message: the pictures stored with UI message ``message_id``."""
        if message_id is None:
            return []
        return [{"id": row["id"], "mime": row["mime"], "tokens": attachments.image_tokens(row["width"], row["height"])}
                for row in self.ctx.db.q("SELECT id, mime, width, height FROM message_images WHERE message_id=? "
                                         "ORDER BY position, id", (message_id,))]

    def _user_message(self, item: "_Pending") -> dict:
        """The transcript entry for a queued user/routine message, pictures included."""
        msg: dict = {"role": "user", "content": item.llm_text or item.text}
        refs = self._attached(item.message_id)
        if refs:
            msg["_images"] = refs
        return msg

    def _close_dangling(self, program_id: int, run_id: int | None, text: str) -> int:
        """Give every unanswered tool call at the end of the transcript a result."""
        ids = compact.dangling_call_ids([m for _, _, m in self._hist_rows(program_id)])
        for call_id in ids:
            self._hist_add(program_id, run_id, {"role": "tool", "tool_call_id": call_id, "content": text})
        return len(ids)

    # -- queue (in memory + pending_inputs, always changed together) ----------------------
    def _enqueue(self, state: _ProgramState, item: _Pending) -> None:
        state.queue.append(item)
        if item.message_id is not None and item.task is None:       # the feature keeps its own record of a task
            red = self._redactor(state.program_id)
            self.ctx.db.x("INSERT OR REPLACE INTO pending_inputs(message_id, program_id, source, routine_id, text, llm_text) "
                          "VALUES(?,?,?,?,?,?)", (item.message_id, state.program_id, item.source, item.routine_id,
                                                  red.text(item.text), red.text(item.llm_text) if item.llm_text else item.llm_text))

    def _dequeue(self, state: _ProgramState, items: list[_Pending] | None = None) -> list[_Pending]:
        """Remove ``items`` (default: everything) from the queue and from pending_inputs."""
        items = list(state.queue) if items is None else items
        gone = {id(item) for item in items}
        kept = [item for item in state.queue if id(item) not in gone]
        state.queue.clear()
        state.queue.extend(kept)
        for item in items:
            if item.message_id is not None:
                self.ctx.db.x("DELETE FROM pending_inputs WHERE message_id=?", (item.message_id,))
        return items

    @staticmethod
    def _has_steering(state: _ProgramState) -> bool:
        """Is a user message waiting to be injected into the current run?"""
        return any(not item.is_routine for item in state.queue)

    def _take_for_run(self, state: _ProgramState, run_id: int, first: bool) -> list[_Pending]:
        """Move what the current run should see next from the queue into the transcript.

        User messages always steer the run in progress. A routine prompt never does: it is a
        task of its own, so it is taken only as the opening message of a run (when it is at the
        head of the queue) and otherwise waits for the run the worker starts next.
        """
        items = [item for n, item in enumerate(state.queue) if not item.is_routine or (first and n == 0)]
        if items and items[0].answer is not None and not self._take_answer(state, run_id, items[0]):
            # The item was closed while its answer waited here. What the user has written since is not lost: it
            # stays in the queue and starts the next run.
            self._dequeue(state, items[:1])
            if not state.stop_requested:            # a stop that is under way keeps its own reason: it can be the user's
                state.stop_reason = STOP_REASONS["closed"]
            raise _Stop()
        self._dequeue(state, items)
        for item in items:
            if item.answer is not None:
                continue                        # written above
            if item.team_run is not None:
                # Written by the server, and not a message of the user: see team_tools.notice.
                with self.ctx.db.tx():
                    self._team_note(state.program_id, run_id, item.text)
                    mid = self._store_message(state.program_id, run_id, "system", "notice", item.chat)
                self._publish("message.created", {"message": self._message(mid)})
                continue
            self._hist_add(state.program_id, run_id, self._user_message(item))
            if item.source == "user":
                self._tell_teams("user_wrote", state.team)
        return items

    def _team_note(self, program_id: int, run_id: int, text: str) -> None:
        self._hist_add(program_id, run_id, {"role": "user", "content": text, "_team_notice": True})

    def _take_answer(self, state: _ProgramState, run_id: int, item: _Pending) -> bool:
        """The user's answer to an item on their list (team_messages.py) starts this run. These are the user's
        words, so they stand in the conversation and in the chat as the user's. But the answer was never in
        ``pending_inputs`` and did not come through ``submit``: it can start a run, and never be taken for the
        answer to a question that the program has asked in its chat. One transaction with the item, which says
        "delivered" exactly when the answer is in the conversation. False: the item was closed meanwhile, and
        nothing is written."""
        teams, mid = self._teams, None
        with self.ctx.db.tx():
            if teams is not None and teams.answer_taken(state.team, item.answer):
                self._hist_add(state.program_id, run_id, {"role": "user", "content": item.text, "_team_answer": item.answer})
                mid = self._store_message(state.program_id, run_id, "user", "text", item.chat, source="user")
        if mid is None:
            return False
        self._publish("message.created", {"message": self._message(mid)})
        self._tell_teams("answer_delivered")
        return True

    def _drop_queue(self, state: _ProgramState) -> None:
        """Nothing in the queue will be worked on, and nothing of it is kept."""
        for item in self._dequeue(state):
            self._task_dropped(item)
            if item.team_run is not None:
                self._tell_teams("dropped", state.program_id, item.team_run)

    def _flush_queue_to_history(self, state: _ProgramState, run_id: int | None,
                                routine_status: str = "skipped: stopped") -> list[_Pending]:
        """The queue will not be worked on (stop, kill, shutdown). User messages stay in the
        transcript for the next run; routine firings are dropped and marked skipped rather than
        recorded as if they had been delivered."""
        items = self._dequeue(state)
        for item in items:
            self._task_dropped(item)
            if item.team_run is not None:
                self._tell_teams("dropped", state.program_id, item.team_run)
                continue
            if item.is_routine:
                if item.routine_id is not None:
                    self.ctx.db.x("UPDATE routines SET last_status=? WHERE id=?", (routine_status, item.routine_id))
                continue
            self._hist_add(state.program_id, run_id, self._user_message(item))
        return items

    # ------------------------------------------------------------------------------------
    # public API (called by the HTTP layer, which audits user actions such as stop, pause,
    # control, reset and kill itself; the runtime audits tool calls, approvals and scheduled routines)
    # ------------------------------------------------------------------------------------
    def status(self, program_id: int) -> dict:
        state = self._states.get(program_id)
        if state is None:
            row = self.ctx.db.one("SELECT paused FROM programs WHERE id=?", (program_id,))
            paused = bool(row and row.get("paused"))
            return {"status": "paused" if paused else "idle", "status_detail": "", "control": "program"}
        if state.phase in ("waiting_user", "waiting_approval"):
            status = state.phase
        elif state.paused and (state.run_id is None or state.at_gate):
            status = "paused"
        else:
            status = state.phase
        return {"status": status, "status_detail": state.detail, "control": state.control}

    def live_messages(self, program_id: int) -> dict[int, dict]:
        """Text of the messages of this program that are streaming right now, as it stands in memory
        (the database copy lags by up to STREAM_PERSIST_S): ``{message_id: {"content",
        "reasoning"}}``. The message list overlays it so a reload mid-stream has no hole between
        the stored text and the next delta; lengths match the ``offset`` of the next delta."""
        out: dict[int, dict] = {}
        for mid, streamer in self._live.items():
            if streamer.program_id == program_id and not streamer.closed:
                out[mid] = {"content": streamer.text("content")[:streamer.sent["content"]],
                            "reasoning": streamer.text("reasoning")[:streamer.sent["reasoning"]]}
        return out

    def held(self) -> str:
        """Why no new work may start because of an upgrade, or because storage.py copies the database; "" when it
        may. Apart from the kill switch: a run that is going on goes on, and can be given the answer it waits for."""
        updates = getattr(self.ctx, "updates", None)
        return (updates.hold() if updates is not None else "") or maintenance(self.ctx)

    def message_held(self, program_id: int, source: str = "user") -> str:
        """``held`` for a message: what a program waits for always gets through, so that its run can finish."""
        state = self._states.get(program_id)
        if source == "user" and state is not None and state.waiter is not None and not state.waiter.done():
            return ""
        return self.held()

    def busy_programs(self) -> list[dict]:
        """The programs with a run, also one that waits for an answer or is paused. An upgrade waits for them."""
        out = []
        for state in self._states.values():
            if state.run_id is not None and not state.deleted:
                program = self._program(state.program_id) or {}
                out.append({"id": state.program_id, "name": program.get("name") or str(state.program_id),
                            "status": self.status(state.program_id)["status"], "queued": len(state.queue)})
        code = getattr(self.ctx, "code", None)
        for program_id in code.busy() if code is not None else ():      # a session of the Code tab works
            if all(item["id"] != program_id for item in out):
                name = (self._program(program_id) or {}).get("name") or str(program_id)
                out.append({"id": program_id, "name": name, "status": "working", "queued": 0})
        return sorted(out, key=lambda item: item["id"])

    def queued_programs(self) -> list[dict]:
        """The programs that are about to start: a message is there, and the run is not yet."""
        out = []
        for state in self._states.values():
            if state.queue and state.run_id is None and not state.paused and not state.deleted and not self.kill:
                program = self._program(state.program_id) or {}
                out.append({"id": state.program_id, "name": program.get("name") or str(state.program_id)})
        return sorted(out, key=lambda item: item["id"])

    def pictures_changed(self, program_id: int) -> None:
        """A clean-up has emptied some: count them again before the next one is stored."""
        state = self._states.get(program_id)
        if state is not None:
            state.image_bytes = None

    def _forget_details(self, program_id: int) -> None:
        storage = getattr(self.ctx, "storage", None)
        if storage is not None:
            storage.limit.forget(program_id)

    def start_queued(self) -> None:
        """After a hold. Otherwise what was queued would wait until somebody sends the next message."""
        for state in self._states.values():
            if state.queue and not state.paused and not self.kill:
                self._ensure_worker(state)
        self._tell_teams("poke")

    async def submit(self, program_id: int, text: str, source: str = "user", *, routine_id: int | None = None,
                     llm_text: str | None = None, images: list[dict] | None = None,
                     delivery_error: str = "", task: dict | None = None) -> dict:
        """``task``: {"feature", "id"} when an admin feature starts this work (a trigger, for example). It is then
        a run of its own, like a routine, and ``source`` says so in the list of runs.

        ``images``: validated pictures attached by the user (attachments.check_image, with
        ``path`` = where each was saved in the program's inbox, or None); ``delivery_error`` says
        why some were not saved. A message may consist of pictures only."""
        if self.kill:
            raise KillSwitchError("The kill switch is on. Turn it off before giving programs new work.")
        images = list(images or [])
        if not isinstance(text, str) or not (text.strip() or images):
            raise ValueError("Message text is empty.")
        self._require_program(program_id)
        text = text.strip()
        state = self._state(program_id)
        answers = state.waiter is not None and not state.waiter.done() and source == "user"
        held = self.message_held(program_id, source)
        if held:
            raise HoldError(held)
        if images:
            # What the model reads: the user's words plus how many pictures there are and where
            # the files are. Whether it also gets to see them is decided per request
            # (_build_messages), since Vision can be switched on or off between turns.
            note = attachments.attachment_note(images, delivery_error)
            llm_text = ((llm_text or text) + "\n\n" + note).strip()
        # A routine prompt never joins the run in progress (see _take_for_run); the run that
        # picks it up stamps the message.
        run_id = None if source == "routine" or routine_id is not None or task is not None else state.run_id
        message = self._add_message(program_id, run_id, "user", "text", content=text,
                                    source="routine" if task is not None else (
                                        source if source in ("user", "routine", "system") else "user"),
                                    images=images)
        if any(not image.get("path") for image in images):
            self._add_message(program_id, run_id, "system", "notice", source="system", content=IMAGES_NOT_SAVED % (
                "image" if len(images) == 1 else "images", delivery_error or "unknown reason"))
        self._touch(program_id)
        if source == "user":
            self._tell_teams("user_wrote", state.team)      # from now on no other program can call this run off
        if answers:
            # ask_user / request_human
            state.waiter.set_result(("message", llm_text or text, message["id"]))
            return message
        self._enqueue(state, _Pending(text=text, source=source, message_id=message["id"],
                                      routine_id=routine_id, llm_text=llm_text, task=task))
        if state.phase == "error":
            state.phase, state.detail = "idle", ""
        if not state.paused:
            self._ensure_worker(state)
        await self._publish_program(program_id)
        return message

    # -- runs that messages from other programs start (team_messages.py) ---------------------
    def is_free(self, program_id: int) -> bool:
        """No run, and nothing that waits for one: the user's own messages always go first."""
        state = self._states.get(program_id)
        return state is None or (state.run_id is None and not state.queue and not state.deleted)

    def start_team_run(self, program_id: int, team_run: int, text: str, chat: str, answer: int | None = None) -> bool:
        """Start a run with a notice of the server. ``team_run``: its row, which says what it may do. Nothing
        is written here: if the run does not come about, the notice is made anew. An older version would
        take a row in ``pending_inputs`` for a message of the user. ``answer``: it is not a notice but the
        user's answer to this item on their list (``_take_answer``). Only a program without a run gets it, so it
        can never meet a question that the program is waiting with."""
        if self._closing or self.routine_blocked(program_id) or not self.is_free(program_id):
            return False
        state = self._state(program_id)
        state.queue.append(_Pending(text=text, source="team", team_run=team_run, chat=chat, answer=answer))
        if state.phase == "error":
            state.phase, state.detail = "idle", ""
        self._ensure_worker(state)
        return True

    def stop_team_run(self, program_id: int, team_run: int, why: str) -> None:
        """Stop this run, if it is the one that is going on or waits. Does not wait for its end."""
        state = self._states.get(program_id)
        if state is not None and state.team is not None and state.team.id == team_run:
            if not state.stop_requested:
                state.stop_reason = STOP_REASONS[why]
                self._in_background(self._finish_stop(state, self._request_stop(state)))
                state.mcp_stop = self._in_background(self._stop_mcp(program_id))
            return
        self.take_back(program_id, team_run)
        self._tell_teams("dropped", program_id, team_run)

    def take_back(self, program_id: int, team_run: int) -> None:
        """The notice of this run is not wanted any more, or its row does not exist."""
        state = self._states.get(program_id)
        if state is not None:
            self._dequeue(state, [item for item in state.queue if item.team_run == team_run])

    def drop_task(self, program_id: int, task: dict) -> None:
        """Work of an admin feature that waits for its turn is not wanted any more."""
        state = self._states.get(program_id)
        if state is not None:
            self._dequeue(state, [item for item in state.queue if item.task == task])

    def team_run_of(self, program_id: int) -> int | None:
        """The row in ``team_runs`` of the run that is going on, or of the notice that waits."""
        state = self._states.get(program_id)
        if state is None:
            return None
        if state.team is not None:
            return state.team.id
        return next((item.team_run for item in state.queue if item.team_run is not None), None)

    def has_team_run(self, program_id: int, team_run: int) -> bool:
        """Is this run going on, or does its notice wait?"""
        state = self._states.get(program_id)
        return state is not None and ((state.team is not None and state.team.id == team_run)
                                      or any(item.team_run == team_run for item in state.queue))

    def works_for_others(self, program_id: int) -> bool:
        """Is a run going on, or about to start, that another program has started?"""
        state = self._states.get(program_id)
        return self.wake_run(program_id) is not None or (
            state is not None and any(item.team_run is not None for item in state.queue))

    def model_address(self, program_id: int) -> list[str] | None:
        """Where the next call of this program's model would go."""
        try:
            return self._address(ProviderConfig.from_row(self._provider_for(self._program(program_id) or {})))
        except _RunError:
            return None

    @staticmethod
    def _address(provider: ProviderConfig) -> list[str]:
        return [provider.protocol, provider.base_url]

    def wake_run(self, program_id: int) -> Any:
        """The run that is going on, if a message from another program has started it."""
        state = self._states.get(program_id)
        return state.team if state is not None and state.team is not None and state.team.kind == "wake" else None

    def add_notice(self, program_id: int, text: str) -> None:
        self._add_message(program_id, None, "system", "notice", source="system", content=text)

    def _in_background(self, job: Any) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(job)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)
        return task

    def is_working(self, program_id: int) -> bool:
        """A run is going on, also one that is paused or waits for an answer."""
        state = self._states.get(program_id)
        return state is not None and state.run_id is not None

    def current_run(self, program_id: int) -> int | None:
        state = self._states.get(program_id)
        return state.run_id if state is not None else None

    def tell(self, program_id: int, notice: str, for_model: str) -> None:
        """Something happened to a program while it was not working. It reads about it in its next run; none is started."""
        self._close_dangling(program_id, None, INTERRUPTED_RESULT)
        self._hist_add(program_id, None, {"role": "user", "content": for_model})
        self._add_message(program_id, None, "system", "notice", source="system", content=notice)

    async def stop(self, program_id: int) -> None:
        """STOP. Messages from other programs then wait until the user releases them; otherwise the next one
        would start the program again at once."""
        self._tell_teams("user_stop", program_id, self.team_run_of(program_id))
        code = getattr(self.ctx, "code", None)
        halted = code.halt(program_id) if code is not None else []      # the session of the Code tab ends as well
        await self._stop(program_id)
        if halted:
            await code.kill(halted)

    async def _stop(self, program_id: int) -> None:
        state = self._states.get(program_id)
        if state is None:
            # No run in this process yet, but TEST CONNECTION (or a run before a restart of the
            # control server) may have left a command MCP server running under programd.
            await self._stop_mcp(program_id)
            return
        state.stop_reason = ""              # also when something else was about to stop it: now it is the user
        if state.run_id is None:
            # Nothing running; messages queued behind a pause stay in the transcript only.
            if state.queue:
                self._flush_queue_to_history(state, None)
            if state.phase == "error":
                state.phase, state.detail = "idle", ""
            await self._publish_program(program_id)
            await self._stop_mcp(program_id)
            return
        await self._finish_stop(state, self._request_stop(state))
        await self._stop_mcp(program_id)

    async def _stop_mcp(self, program_id: int) -> None:
        """Cancel the program's in-flight MCP calls and stop its stdio MCP servers (stop, pause,
        reset, delete). They start again by themselves with the next run that uses them."""
        manager = getattr(self.ctx, "mcp", None)
        if manager is None:
            return
        slug = (self._program(program_id) or {}).get("slug")
        try:
            await asyncio.wait_for(manager.stop_program(program_id, slug), MCP_STOP_WAIT_S)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("stopping MCP servers of program %s failed", program_id, exc_info=True)

    def _request_stop(self, state: _ProgramState) -> tuple[str, str] | None:
        """Halt the run right now, without awaiting anything: set the flag and cancel whatever
        the run is waiting on (model stream, tool call, approval, ask_user). Returns the programd
        call that was in flight — it must be read before the cancellation clears it — so
        ``_finish_stop`` can tell programd to kill the process behind it."""
        state.stop_requested = True
        call = state.current_call
        if state.op is not None and not state.op.done():
            state.op.cancel()
        return call

    async def _finish_stop(self, state: _ProgramState, call: tuple[str, str] | None) -> None:
        """Tell programd to cancel ``call`` and wait for the run to unwind — at the same time, so a
        programd that does not answer cannot delay anything but its own round trip."""
        async def cancel_tool() -> None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(_maybe_await(self.ctx.programd.cancel(*call)), PROGRAMD_CANCEL_WAIT_S)

        async def wait_done() -> None:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(state.run_done.wait(), STOP_WAIT_S)

        if call is not None:
            await asyncio.gather(cancel_tool(), wait_done())
        else:
            await wait_done()

    async def set_paused(self, program_id: int, paused: bool) -> None:
        self._require_program(program_id)
        paused = bool(paused)
        state = self._state(program_id)
        self.ctx.db.x("UPDATE programs SET paused=? WHERE id=?", (1 if paused else 0, program_id))
        state.paused = paused
        if paused:
            state.resume.clear()
            await self._stop_mcp(program_id)
        else:
            state.resume.set()
            if state.queue and not self.kill:
                self._ensure_worker(state)
            self._tell_teams("poke")
        await self._publish_program(program_id)

    def pauses_changed(self, flags: dict[int, bool]) -> None:
        """A unit was paused or resumed, and ``programs.paused`` says so already (teams.sync_pauses). All runs
        notice it at once: stopping MCP servers can take a while for each program."""
        for program_id, paused in flags.items():
            state = self._states.get(program_id)
            if state is not None:
                state.paused = paused
                if paused:
                    state.resume.clear()
                else:
                    state.resume.set()
                    if state.queue and not self.kill:
                        self._ensure_worker(state)
        for program_id in [p for p, paused in flags.items() if paused]:
            stopping = self._in_background(self._stop_mcp(program_id))
            if program_id in self._states:
                self._states[program_id].mcp_stop = stopping

    async def set_control(self, program_id: int, holder: str) -> None:
        if holder not in ("user", "program"):
            raise ValueError("holder must be 'user' or 'program'.")
        self._require_program(program_id)
        state = self._state(program_id)
        if state.control == holder:
            return
        state.control = holder
        if holder == "program":
            state.human_used = True
            if state.waiter is not None and not state.waiter.done() and state.waiter_kind == "human":
                state.waiter.set_result(("control", "", None))
        elif state.current_call is not None and state.current_tool in SCREEN_TOOLS:
            # The program is in the middle of a click / typing / navigation: stop it now, so two
            # hands are not on the same mouse and keyboard. programd answers that call with an
            # ordinary "cancelled" result, which _do_tool explains to the model.
            call = state.current_call
            state.control_cancelled = call[1]

            async def cancel() -> None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(_maybe_await(self.ctx.programd.cancel(*call)), PROGRAMD_CANCEL_WAIT_S)

            self._in_background(cancel())
        await self._publish_program(program_id)

    async def resolve_approval(self, approval_id: int, decision: str, always: bool = False) -> dict:
        if decision not in ("approve", "deny"):
            raise ValueError("decision must be 'approve' or 'deny'.")
        db = self.ctx.db
        row = db.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
        if row is None:
            raise LookupError("No such approval.")
        if row["status"] != "pending":
            raise RuntimeError("This approval was already %s." % row["status"])
        state = self._states.get(row["program_id"])
        future = state.approvals.get(approval_id) if state is not None else None
        if future is None or future.done():
            # Nobody is waiting for it any more (run stopped / server restarted).
            db.x("UPDATE approvals SET status='expired' WHERE id=?", (approval_id,))
            approval = self._approval(row, "expired")
            self._publish("approval.resolved", {"approval": approval})
            raise RuntimeError("This approval is no longer needed; the run has ended.")
        if always and decision == "approve" and row["tool"] in hostgpu.TOOLS:
            raise AlwaysRefused(GPU_ALWAYS_REFUSED)
        if (always and decision == "approve" and row["tool"] not in team_tools.ALWAYS_TOOLS and self._teams is not None
                and self._teams.protected(state.team)):
            raise AlwaysRefused(ALWAYS_REFUSED)
        if always and decision == "approve" and self._approval(row).get("rule"):
            raise AlwaysRefused(RULE_ALWAYS_REFUSED)
        if always and decision == "approve" and not outside.can_always(
                self._program(row["program_id"]) or {}, row["tool"], _loads(row["args"], {})):
            raise NeverAlways(NEVER_ALWAYS)
        status = "approved" if decision == "approve" else "denied"
        db.x("UPDATE approvals SET status=? WHERE id=?", (status, approval_id))
        if always and decision == "approve":
            program = self._program(row["program_id"])
            if program is not None:
                allowed = _loads(program.get("allowed_tools"), [])
                grant = state.grants.get(approval_id) or row["tool"]
                if grant not in allowed:
                    allowed.append(grant)
                    db.x("UPDATE programs SET allowed_tools=? WHERE id=?", (_dumps(allowed), row["program_id"]))
        approval = self._approval(row, status)
        self._audit("user", "approval." + decision, {"approval_id": approval_id, "program_id": row["program_id"], "tool": row["tool"],
                                                     "always": bool(always), **_behind(approval.get("origin"))})
        self._publish("approval.resolved", {"approval": approval})
        future.set_result(status)
        if always and decision == "approve":
            await self._publish_program(row["program_id"])
        return approval

    def expire_gpu_approvals(self, program_id: int | None = None) -> None:
        """Something has changed on which a yes to a GPU tool depends (gpu.py): what waits for one is over."""
        for state in list(self._states.values()):
            if program_id is not None and state.program_id != program_id:
                continue
            for approval_id, future in list(state.approvals.items()):
                row = self.ctx.db.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
                if row is None or row["tool"] not in hostgpu.TOOLS or future.done():
                    continue
                self.ctx.db.x("UPDATE approvals SET status='expired' WHERE id=?", (approval_id,))
                future.set_result("expired")
                self._publish("approval.resolved", {"approval": self._approval(row, "expired")})

    def _approval(self, row: dict, status: str | None = None) -> dict:
        """The API object, with the other programs that are behind the call (kept in the tool card)."""
        row = dict(row, status=status or row["status"])
        if _serialize is not None:
            _serialize.attach_origins(self.ctx.db, [row])
        return serialize_approval(row)

    async def reset(self, program_id: int) -> None:
        self._require_program(program_id)
        self._tell_teams("user_reset", program_id, self.team_run_of(program_id))
        await self._stop(program_id)
        state = self._state(program_id)
        self._drop_queue(state)
        self._context_full.discard(program_id)
        db = self.ctx.db
        with db.tx():
            db.x("DELETE FROM pending_inputs WHERE program_id=?", (program_id,))
            db.x("DELETE FROM history WHERE program_id=?", (program_id,))
            db.x("DELETE FROM message_images WHERE program_id=?", (program_id,))
            db.x("DELETE FROM messages WHERE program_id=?", (program_id,))
            # Those of the Code tab belong to its session, which goes on.
            db.x("DELETE FROM approvals WHERE program_id=? AND tool NOT GLOB 'code_*'", (program_id,))
        state.images_ok.clear()         # row ids start over: nothing known about the next pictures
        state.image_bytes = None
        self._forget_details(program_id)
        state.phase, state.detail = "idle", ""
        program = self._program(program_id)
        if self._gpu is not None and program is not None:
            await self._gpu.forget_jobs(program["slug"])
        await self._publish_program(program_id)

    async def set_kill(self, on: bool) -> None:
        on = bool(on)
        if not on and self.kill:
            self._tell_teams("released")
        self.kill = on

        def store() -> None:
            self.ctx.db.x("INSERT INTO settings(key, value) VALUES('kill', ?) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value", ("1" if on else "0",))
        if on and self._teams is not None:
            try:
                with self._teams.change():      # one transaction: what programs have sent each other ends with it
                    store()
                    self._teams.kill()
            except Exception:
                log.exception("team messages: closing them for the kill switch failed")
                store()
        else:
            store()
        if on:
            gpu = self._gpu
            gpu_end = asyncio.ensure_future(gpu.kill()) if gpu is not None else None    # does not wait for the runs
            # Every run is halted in this same event-loop tick, before anything is awaited; only
            # then are the slow parts (programd round trips, runs unwinding) waited for, together.
            states = list(self._states.values())
            code = getattr(self.ctx, "code", None)
            halted = code.halt() if code is not None else []
            running = [(state, self._request_stop(state)) for state in states if state.run_id is not None]
            if running:
                await asyncio.gather(*(self._finish_stop(state, call) for state, call in running),
                                     return_exceptions=True)
            if halted:
                with contextlib.suppress(Exception):
                    await code.kill(halted)
            for state in states:
                with contextlib.suppress(Exception):
                    if state.run_id is None:
                        await self._stop(state.program_id)      # idle: queue to the transcript, clear errors
                if state.queue:
                    self._flush_queue_to_history(state, None)
            manager = getattr(self.ctx, "mcp", None)
            if manager is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(manager.stop_all(), MCP_STOP_WAIT_S * 2)
            if gpu_end is not None:
                try:
                    await asyncio.wait_for(gpu_end, GPU_STOP_WAIT_S)
                except Exception:       # it is written down, and said again at the next contact
                    log.exception("ending the GPU jobs for the kill switch failed")
        self._publish("grid.updated", {"kill": on})

    async def program_deleted(self, program_id: int) -> None:
        if getattr(self.ctx, "code", None) is not None:
            await self.ctx.code.stop_program(program_id)
        slug = (self._program(program_id) or {}).get("slug") or ""
        state = self._states.get(program_id)
        if state is not None:
            state.deleted = True
            self._drop_queue(state)
            if state.worker is not None and not state.worker.done():
                state.stop_requested = True
                state.worker.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await state.worker
            self._states.pop(program_id, None)
        await self._stop_mcp(program_id)
        manager = getattr(self.ctx, "mcp", None)
        if manager is not None:
            with contextlib.suppress(Exception):
                manager.forget_program(program_id)
        db = self.ctx.db
        with db.tx():
            for table in ("history", "message_images", "messages", "approvals", "runs", "pending_inputs"):
                db.x("DELETE FROM %s WHERE program_id=?" % table, (program_id,))
        self._forget_details(program_id)
        if self._admin is not None:
            self._admin.program_deleted(program_id, slug)

    async def test_provider(self, provider_row: dict) -> dict:
        return await llm.test_provider(provider_row, session=self._http(), backoff_base=self.llm_backoff)

    async def test_program_model(self, program_id: int) -> dict:
        """The provider test with the provider and model a run of this program would use. Needs no
        desktop and leaves the chat alone, so it also works while the program is paused."""
        program = self._program(program_id)
        if program is None:
            raise LookupError("No such program")
        out = {"ok": False, "tools_ok": False, "detail": "", "latency_ms": 0,
               "provider_id": None, "provider_name": "", "model": "", "override": False}
        try:
            row = self._provider_for(program)
        except _RunError as exc:
            return dict(out, detail=str(exc))
        provider = ProviderConfig.from_row(row)
        override = self._model_override(program)
        out.update(provider_id=provider.id, provider_name=provider.name,
                   model=override or provider.model, override=bool(override))
        out.update(await llm.test_provider(row, session=self._http(), backoff_base=self.llm_backoff,
                                           override=override))
        return out

    async def list_models(self, provider_row: dict) -> list[str]:
        return await llm.list_models(provider_row, session=self._http())

    def forget_provider(self, provider_id: Any) -> None:
        """Drop what was learnt about a provider (reasoning echo mode, token calibration,
        stream_options support). For the API layer to call when a provider row is edited or
        deleted; the caches also key on base URL, model and extra_body, so most edits start
        afresh even without it."""
        for cache in (self._reasoning_mode, self._token_ratio):
            for key in [k for k in cache if k[0] == provider_id]:
                del cache[key]
        self._no_stream_options = {k for k in self._no_stream_options if k[0] != provider_id}
        for key in [k for k in self._quirks if k[0] == provider_id]:
            del self._quirks[key]

    # -- routines -------------------------------------------------------------------------
    def routine_blocked(self, program_id: int) -> str | None:
        """Why a routine for this program must be skipped right now (None = may run)."""
        if self.kill:
            return "kill switch is on"
        program = self._program(program_id)
        if program is None:
            return "program no longer exists"
        if bool(program.get("paused")) or (program_id in self._states and self._states[program_id].paused):
            return "program is paused"
        if self.held():
            return "an upgrade is waiting or running"
        return None

    def routine_busy(self, program_id: int, routine_id: int | None) -> str | None:
        """Why this routine must not fire again yet: its previous firing is still queued or being
        worked on (which includes a run parked on ask_user or an approval). None = may fire."""
        state = self._states.get(program_id)
        if state is None or routine_id is None:
            return None
        if routine_id in state.run_routines or any(item.routine_id == routine_id for item in state.queue):
            return ROUTINE_BUSY
        return None

    async def fire_routine(self, routine: dict, manual: bool = False) -> dict:
        name = " ".join(str(routine.get("name") or "routine").split())
        prompt_text = str(routine.get("prompt") or "").strip()
        if not prompt_text:
            raise ValueError("The routine has no prompt.")
        if not manual:      # RUN NOW is audited by the API layer as a user action
            self._audit("system", "routine.run", {"id": routine.get("id"), "program_id": routine.get("program_id"), "name": name})
        return await self.submit(
            routine["program_id"], prompt_text, source="routine", routine_id=routine.get("id"),
            llm_text='[Scheduled routine "%s" — started automatically, the user may not be watching]\n\n%s' % (name, prompt_text))

    async def run_routine(self, routine_id: int) -> dict:
        """Run a routine now (the RUN NOW button)."""
        row = self.ctx.db.one("SELECT * FROM routines WHERE id=?", (routine_id,))
        if row is None:
            raise LookupError("No such routine.")
        if self.kill:
            raise KillSwitchError("The kill switch is on.")
        blocked = self.routine_blocked(row["program_id"])
        blocked = blocked or self.routine_busy(row["program_id"], routine_id)
        if blocked:
            raise RuntimeError("Cannot run the routine: %s." % blocked)
        self.ctx.db.x("UPDATE routines SET last_run_at=? WHERE id=?", (to_iso(utc_now()), routine_id))
        message = await self.fire_routine(row, manual=True)
        self.scheduler.poke()
        return message

    # ------------------------------------------------------------------------------------
    # worker
    # ------------------------------------------------------------------------------------
    def _ensure_worker(self, state: _ProgramState) -> None:
        if self._closing or state.deleted:
            return
        if state.worker is None or state.worker.done():
            state.worker = asyncio.get_running_loop().create_task(
                self._worker(state), name="cybertron-program-%d" % state.program_id)

    async def _worker(self, state: _ProgramState) -> None:
        while state.queue and not state.paused and not self.kill and not state.deleted and not self.held():
            try:
                await self._run(state)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("run for program %s crashed", state.program_id)
                self._drop_queue(state)

    async def _interruptible(self, state: _ProgramState, awaitable: Any) -> Any:
        """Await something that ``stop()`` may cancel; raises _Stop when it did."""
        if state.stop_requested:
            if inspect.iscoroutine(awaitable):
                awaitable.close()
            raise _Stop()
        task = asyncio.ensure_future(awaitable)
        state.op = task
        try:
            return await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            being_cancelled = current is not None and current.cancelling() > 0
            if state.stop_requested and not being_cancelled:
                raise _Stop() from None
            raise
        finally:
            state.op = None
            if not task.done():
                task.cancel()

    async def _gate(self, state: _ProgramState) -> None:
        """Hold here while the program is paused."""
        if not state.paused:
            return
        state.at_gate = True
        await self._publish_program(state.program_id)
        try:
            while state.paused:
                await self._interruptible(state, state.resume.wait())
        finally:
            state.at_gate = False
        await self._publish_program(state.program_id)

    @staticmethod
    def _model_override(program: dict) -> str:
        """The program's own model name; ``""`` = use the provider's."""
        return (program.get("model") or "").strip()

    def _provider_for(self, program: dict) -> dict:
        db = self.ctx.db
        row = None
        if program.get("provider_id"):
            row = db.one("SELECT * FROM providers WHERE id=?", (program["provider_id"],))
        if row is None:
            row = db.one("SELECT * FROM providers WHERE is_default=1 ORDER BY id LIMIT 1")
        if row is None:
            row = db.one("SELECT * FROM providers ORDER BY id LIMIT 1")
        if row is None:
            raise _RunError("No LLM provider is configured. Add one in Settings → LLM providers.")
        return row

    def vision_info(self, program_id: int) -> tuple[bool, str, int]:
        """``(vision, protocol, context tokens)`` of the provider this program's next model call
        would use; ``(False, "openai", 0)`` when there is none."""
        try:
            provider = ProviderConfig.from_row(self._provider_for(self._program(program_id) or {}))
        except _RunError:
            return False, "openai", 0
        return bool(provider.vision), provider.protocol or "openai", int(provider.context_tokens or 0)

    async def _run(self, state: _ProgramState) -> None:
        db = self.ctx.db
        program_id = state.program_id
        program = self._program(program_id)
        if program is None:
            self._dequeue(state)
            return
        source = state.queue[0].source if state.queue else "user"
        task = state.queue[0].task if state.queue else None
        teams, team = self._teams, None
        if teams is not None:
            team_run = state.queue[0].team_run if state.queue else None
            team = teams.begin(program_id, source, team_run)
            if team is None:                    # called off before it began
                self._dequeue(state, [state.queue[0]])
                self._tell_teams("dropped", program_id, team_run)
                return
        run_id = db.x("INSERT INTO runs(program_id, source, status, steps, started_at, prompt_tokens, completion_tokens) "
                      "VALUES(?,?,'running',0,?,0,0)", (program_id, source, now_iso()))
        state.run_id = run_id
        state.run_routines = set()
        state.stop_requested = False
        state.stop_reason = ""
        state.team = team
        state.info = {"run_id": run_id, "program_id": program_id, "source": source, "task": task}
        state.run_done.clear()
        routine_ids: list[int] = []
        outcome, error = "done", ""
        steps = 0
        truncated_steps = 0
        first = True
        streamer: _Streamer | None = None
        try:
            if team is not None:
                teams.started(team, run_id)
            self._note("run_started", run_id=run_id, program_id=program_id, source=source, task=task)
            await self._set_status(state, "working", "starting")
            if state.mcp_stop is not None and not state.mcp_stop.done():
                # Of the run before this one, which was called off: otherwise it would take away those of this run.
                await self._interruptible(state, asyncio.wait({state.mcp_stop}))
            system_prompt: str | None = None
            while True:
                if state.stop_requested or self.kill:
                    raise _Stop()
                await self._gate(state)
                stuck = ""
                if self._admin is not None:     # its files are being put back to a snapshot
                    stuck = await self._interruptible(state, self._admin.snapshots.wait(program_id))
                for item in self._take_for_run(state, run_id, first):
                    if item.routine_id is not None:
                        routine_ids.append(item.routine_id)
                        state.run_routines.add(item.routine_id)
                    if item.message_id is not None:
                        db.x("UPDATE messages SET run_id=? WHERE id=? AND run_id IS NULL", (run_id, item.message_id))
                first = False
                if stuck:                       # after the messages were taken, or they would start the next run at once
                    raise _RunError(stuck)
                program = self._program(program_id)
                if program is None:
                    raise _Stop()
                max_steps = int(program.get("max_steps") or DEFAULT_MAX_STEPS)
                calls_left = teams.calls(team, max_steps) if teams is not None else None
                if calls_left is not None and calls_left[0] <= 0:
                    outcome = "max_steps"
                    self._add_message(program_id, run_id, "system", "notice", source="system", content=(
                        "Reached the limit of %d model calls for a run that another program has started, and stopped."
                        % calls_left[1]))
                    break
                if calls_left is None and steps >= max_steps:
                    outcome = "max_steps"
                    self._add_message(program_id, run_id, "system", "notice", source="system", content=(
                        "Reached the step limit (%d model calls) for one run and stopped. Send a message to "
                        "continue, or raise the limit in the program's settings." % max_steps))
                    break
                provider_row = self._provider_for(program)
                provider = ProviderConfig.from_row(provider_row)
                provider_key = self._provider_key(provider)
                override = self._model_override(program)
                model = override or provider.model
                # The client lives for one step; the set it fills (max_completion_tokens instead
                # of max_tokens, no temperature…) is ours and is handed to the next one.
                client = LLMClient(provider, session=self._http(), backoff_base=self.llm_backoff,
                                   stream_options=provider_key not in self._no_stream_options,
                                   quirks=self._quirks.setdefault(self._model_key(provider, model), set()))
                try:
                    if system_prompt is None:
                        mcp_tools = await self._prepare_tools(state, program, run_id)
                        more: dict = {} if mcp_tools is None else {"mcp_tools": mcp_tools}
                        if state.toolset is not None and state.toolset.names & team_tools.TEAM_TOOL_NAMES:
                            more["team"] = teams.prompt_info(team, state.toolset.names)
                        if state.toolset is not None and "gpu_capabilities" in state.toolset.names:
                            more["gpu"] = True
                        secrets = self._secrets_to_hide(program_id)
                        if secrets:
                            more["hide"] = functools.partial(team_tools.mask, secrets=secrets)
                        system_prompt = await prompt.build_system_prompt(self.ctx, program, control=state.control, **more)
                        if self._admin is not None:
                            system_prompt += self._admin.rules.prompt(program_id)
                    if calls_left is not None:
                        self._keep_calls_for_reply(state, run_id, calls_left[0])
                    await self._model_allowed(state, program, provider, model, run_id, source, system_prompt)
                    # After a reply that stopped at the context window the estimate has just been
                    # shown wrong, so condense no matter what it says.
                    await self._compact_if_needed(state, client, provider, model, system_prompt, run_id,
                                                  force=program_id in self._context_full)
                    self._context_full.discard(program_id)
                    await self._set_status(state, "working", "thinking")
                    streamer = _Streamer(self, program_id, run_id, source)
                    result = await self._model_step(state, client, provider, model, system_prompt, run_id, streamer)
                except LLMError as exc:
                    raise _RunError(llm.explain_error(exc, provider, override)) from exc
                finally:
                    # The client lives for one step; what it learnt about the server must not.
                    if client.stream_options_rejected:
                        self._no_stream_options.add(provider_key)
                steps += 1
                usage = result.usage or {}
                db.x("UPDATE runs SET steps=?, prompt_tokens=prompt_tokens+?, completion_tokens=completion_tokens+? "
                     "WHERE id=?", (steps, int(usage.get("prompt_tokens") or 0),
                                    int(usage.get("completion_tokens") or 0), run_id))
                result.content, result.reasoning = _well_formed(result.content), _well_formed(result.reasoning)
                streamer.finish(result.content, result.reasoning)
                streamer = None
                calls = self._record_assistant(program_id, run_id, result)
                finish = (result.finish_reason or "").lower()
                cut_off = finish in _TRUNCATED_FINISH
                context_full = finish in _CONTEXT_FINISH
                if context_full:
                    self._context_full.add(program_id)      # the next model call (this run or a later one)
                if not calls:
                    steering = self._has_steering(state)
                    if context_full:
                        # Not the output limit, so "raise max output tokens" would be the wrong
                        # advice. The next model call of this program condenses first (see above and
                        # _chat, which already corrected the token estimate).
                        self._add_message(program_id, run_id, "system", "notice", source="system", content=(
                            "The %s because the conversation filled the model's context window. Send "
                            "\"continue\": the earlier conversation is condensed first. If this keeps happening, "
                            "the provider's context tokens are set higher than the model's real window."
                            % ("reply was cut off" if result.content.strip() else "model returned an empty reply")))
                    elif not result.content.strip() and not steering:
                        self._add_message(program_id, run_id, "system", "notice", source="system", content=(
                            "The model returned an empty reply%s." % (" (output limit reached)" if cut_off else "")))
                    elif result.content.strip() and cut_off:
                        self._add_message(program_id, run_id, "system", "notice", source="system", content=(
                            "The reply was cut off at the model's output limit. Send \"continue\" for the rest, "
                            "or raise max output tokens in the provider's settings."))
                    if steering:
                        continue            # the user said something while the model was answering
                    owed = teams.unanswered(team) if team is not None and not team.reminded else []
                    if owed:
                        team.reminded = True
                        self._team_note(program_id, run_id, team_tools.REMINDER % team_tools.numbers(owed))
                        continue
                    break
                for call in calls:
                    await self._gate(state)
                    await self._do_tool(state, program, provider, run_id, call, source)
                if any(call["truncated"] for call in calls):
                    # Each retry costs a full-length completion; a model that keeps overrunning
                    # the output limit is stopped instead of looping until max_steps.
                    truncated_steps += 1
                    if truncated_steps >= MAX_TRUNCATED_STEPS and context_full:
                        raise _RunError(
                            "Stopped: %d times in a row the model's tool call was cut off because the "
                            "conversation fills the model's context window, even after condensing it. Check "
                            "that the provider's context tokens (%d) are not higher than the model's real "
                            "window, or reset the conversation." % (truncated_steps, provider.context_tokens))
                    if truncated_steps >= MAX_TRUNCATED_STEPS:
                        raise _RunError(
                            "Stopped: %d times in a row the model's tool call was cut off at the output limit%s "
                            "before it was complete, so nothing could run. Raise max output tokens in the "
                            "provider's settings, or ask for the work in smaller pieces." % (
                                truncated_steps, " (%d tokens)" % provider.max_output_tokens
                                if provider.max_output_tokens else ""))
                else:
                    truncated_steps = 0
        except _Stop:
            outcome = "stopped"
        except asyncio.CancelledError:
            outcome = "interrupted"
            raise
        except (LLMError, _RunError) as exc:
            outcome, error = "error", str(exc)
        except Exception as exc:
            log.exception("run %s for program %s failed", run_id, program_id)
            outcome, error = "error", "Internal error: %s: %s" % (exc.__class__.__name__, exc)
        finally:
            await self._finish_run(state, run_id, outcome, error, streamer, routine_ids, source)

    async def _finish_run(self, state: _ProgramState, run_id: int, outcome: str, error: str,
                          streamer: _Streamer | None, routine_ids: list[int], source: str) -> None:
        db = self.ctx.db
        program_id = state.program_id
        error = self._redactor(program_id).text(error)
        try:
            if state.deleted:
                return
            if streamer is not None and not streamer.closed:
                # The stream was cut (stop / error): keep what arrived, in the UI and the transcript.
                streamer.finish()
                partial = streamer.text("content").strip()
                if partial:
                    self._hist_add(program_id, run_id, {"role": "assistant", "content": partial})
            closing = (state.stop_reason or CANCELLED_RESULT) if outcome == "stopped" else (
                INTERRUPTED_RESULT if outcome == "interrupted" else "No result: the run ended before this call finished.")
            self._close_dangling(program_id, run_id, closing)
            self._sweep_tool_messages(program_id, run_id)
            for approval_id, future in list(state.approvals.items()):
                if not future.done():
                    future.cancel()
                row = db.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
                if row is not None and row["status"] == "pending":
                    db.x("UPDATE approvals SET status='expired' WHERE id=?", (approval_id,))
                    self._publish("approval.resolved", {"approval": self._approval(row, "expired")})
            state.approvals.clear()
            if outcome == "interrupted" or (outcome == "stopped" and (self.kill or not state.stop_reason)):
                # Unconsumed steering messages stay in the transcript for the next run. When it was not the user
                # who stopped this one, that run starts now: nobody has called off what is queued.
                self._flush_queue_to_history(state, run_id)
            if outcome == "stopped":
                self._add_message(program_id, run_id, "system", "notice", source="system",
                                  content=state.stop_reason or "Stopped by the user.")
            elif outcome == "error":
                self._add_message(program_id, run_id, "system", "error", source="system", content=error)
            db.x("UPDATE runs SET status=?, ended_at=?, error=? WHERE id=?", (outcome, now_iso(), error or None, run_id))
            for routine_id in routine_ids:
                db.x("UPDATE routines SET last_status=? WHERE id=?",
                     ("ok" if outcome in ("done", "max_steps") else "error", routine_id))
            self._touch(program_id)
        except Exception:
            log.exception("finishing run %s failed", run_id)
        finally:
            if streamer is not None and streamer.mid is not None:
                self._live.pop(streamer.mid, None)
            if streamer is not None and streamer.timer is not None:
                streamer.timer.cancel()
                streamer.timer = None
            info, state.info = state.info, {}
            if self._admin is not None and not state.deleted:
                self._note("run_ended", run_id=run_id, program_id=program_id, outcome=outcome, error=error,
                           reason=state.stop_reason)
                self._admin.run_ended({**info, "outcome": outcome, "error": error})
            team, state.team = state.team, None
            if team is not None:
                self._tell_teams("end", team, outcome)      # also lets in what waited for this run to end
                if team.id is not None:                     # after it: what stays there says what is still open
                    self._tell_teams("put_away_results", program_id, run_id)
            state.run_id = None
            state.run_routines = set()
            state.toolset = None
            state.current_call = None
            state.current_tool = ""
            state.waiter = None
            state.op = None
            state.at_gate = False
            state.stop_requested = False
            state.stop_reason = ""
            if outcome == "error":
                state.phase, state.detail = "error", " ".join(error.split())[:200]
            else:
                state.phase, state.detail = "idle", ""
            state.run_done.set()
            if outcome != "interrupted":
                with contextlib.suppress(Exception):
                    await self._publish_program(program_id)

    # ------------------------------------------------------------------------------------
    # tools of a run
    # ------------------------------------------------------------------------------------
    def _toolset(self, program_id: int) -> _RunTools:
        state = self._states.get(program_id)
        return state.toolset if state is not None and state.toolset is not None else self._base_tools

    async def _prepare_tools(self, state: _ProgramState, program: dict, run_id: int) -> dict | None:
        """Build this run's tool list: the fixed tools, those of its MCP servers, and those for messages to
        other programs. In a run that another program's question has started, only what is on the list of
        team_tools.READ_ONLY_TOOLS; its MCP servers are then not even contacted. Returns what
        ``_mcp_tools`` does."""
        teams = self._teams
        read_only = teams is not None and teams.read_only(state.team)
        if read_only:
            state.toolset, by_resource = self._base_tools, {}
        else:
            by_resource = await self._mcp_tools(state, program, run_id)
            if secret_requests.usable(self.ctx, program["id"]):
                self._set_tools(state, [*state.toolset.tools, secret_requests.TOOL])
        if teams is not None and teams.offers(state.team):
            self._set_tools(state, [*state.toolset.tools, *teams.tools(state.team)])
        gpu = self._gpu if not read_only else None
        if gpu is not None and (offered := gpu.tools.offered(program)):
            self._set_tools(state, [*state.toolset.tools, *offered])
        more = self._admin.machines.tools() if self._admin is not None and not read_only else []
        if more:
            self._set_tools(state, [*state.toolset.tools, *more])
        if not read_only and self._is_lead(state.program_id):
            self._set_tools(state, [*state.toolset.tools, outside.CARD_SPEC])
        if read_only:
            self._set_tools(state, [t for t in state.toolset.tools if t["function"]["name"] in team_tools.READ_ONLY_TOOLS])
        return by_resource

    def _is_lead(self, program_id: int) -> bool:
        """Was it made from a team template, as the lead of the team? Only the lead has the approval card."""
        try:
            return outside.is_lead(self.ctx.db, program_id)
        except Exception:               # a test without these tables
            log.debug("no template table", exc_info=True)
            return False

    async def _with_reach(self, state: _ProgramState, program: dict, name: str) -> dict:
        """The program's row, with what ``outside.needs_card`` needs to know besides. That it has no network is only
        believed when the VM has said so lately and nobody is changing it."""
        if not outside.chosen(program) or not outside.depends_on_network(name):
            return program
        cut_off = getattr(getattr(self.ctx, "programs", None), "cut_off", None)
        sure = cut_off is not None and bool(await self._interruptible(state, cut_off(program["id"])))
        program = dict(self._program(program["id"]) or program)        # again, after the wait
        program["unsure_reach"] = not sure
        manager = getattr(self.ctx, "mcp", None)
        if manager is not None:
            program["command_servers"] = any(
                cfg.get("transport") == "stdio" and cfg.get("enabled") is not False
                for cfg in (_loads(row.get("mcp"), {}) for row in manager.rows_for_program(program["id"])))
        return program

    @staticmethod
    def _set_tools(state: _ProgramState, tools: list[dict]) -> None:
        state.toolset = _RunTools(tools, {t["function"]["name"] for t in tools}, compact.estimate_tokens(tools),
                                  dict(state.toolset.mcp) if state.toolset is not None else {})

    def _keep_calls_for_reply(self, state: _ProgramState, run_id: int, left: int) -> None:
        """The last calls of a run that other programs have started are for the answers it owes."""
        team = state.team
        owed = self._teams.unanswered(team) if left <= team_messages.LAST_CALLS and not team.last_calls else []
        if owed:
            team.last_calls = team.reminded = True
            self._set_tools(state, [t for t in team_tools.TEAM_TOOLS if t["function"]["name"] == "team_reply"])
            self._team_note(state.program_id, run_id, team_tools.LAST_CALLS % (left, "" if left == 1 else "s", *team_tools.numbers(owed)))

    async def _mcp_tools(self, state: _ProgramState, program: dict, run_id: int) -> dict | None:
        """The fixed tools plus the tools of the program's MCP servers
        (its own and the shared ones). Servers without a fresh tool list are asked first, with
        a short timeout; one that fails is left out and the user is told once. Returns
        ``{resource id: [function names]}`` for the system prompt (None: no MCP support)."""
        state.toolset = self._base_tools
        manager = getattr(self.ctx, "mcp", None)
        if manager is None:
            return None
        try:
            rows = manager.rows_for_program(program["id"])
            if not rows:
                return {}
            await self._set_status(state, "working", "connecting to MCP servers")
            found = await self._interruptible(state, manager.toolset(program))
        except (_Stop, asyncio.CancelledError):
            raise
        except Exception:
            log.exception("building the MCP tool list for program %s failed", program.get("slug"))
            return {}
        if found.notices:
            self._add_message(state.program_id, run_id, "system", "notice", source="system",
                              content="\n\n".join(found.notices))
        by_resource: dict = {row["id"]: [] for row in rows}
        for name, ref in found.refs.items():
            by_resource.setdefault(ref.resource_id, []).append(name)
        if found.specs:
            tools = list(self.tools) + list(found.specs)
            state.toolset = _RunTools(tools, {t["function"]["name"] for t in tools},
                                      compact.estimate_tokens(tools), dict(found.refs))
        return by_resource

    # ------------------------------------------------------------------------------------
    # LLM step
    # ------------------------------------------------------------------------------------
    def _build_messages(self, system_prompt: str, program_id: int, run_id: int, provider: ProviderConfig,
                        mode: str, skip: dict | None = None, sent: list[dict] | None = None) -> list[dict]:
        """The request for one model call. ``skip``: ``{picture key: why}`` for pictures to
        leave out this time (see _model_step); ``sent`` collects ``{"key", "tokens"}`` of every
        picture that was put into the request. A picture key is ``("tool", messages.id)`` or
        ``("user", message_images.id)``."""
        skip = dict(skip or {})
        rows = self._hist_rows(program_id)
        secrets = self._secrets_to_hide(program_id)
        prepared: list[dict] = []
        for _, rid, msg in rows:
            msg = dict(msg)
            if msg.get("role") == "assistant" and "reasoning_content" in msg:
                keep = mode == "all" or (mode == "run" and rid == run_id and bool(msg.get("tool_calls")))
                if not keep or not msg["reasoning_content"]:
                    del msg["reasoning_content"]
            if isinstance(msg.get("_team"), dict):
                # Another program's text, in full only in the run that has read it, and as it was sent.
                # (Otherwise the sender could put guesses into it and ask which one was hidden.) Not when the
                # model is somewhere else meanwhile: the user has not agreed to send it there.
                if rid != run_id or msg["_team"].get("provider") != self._address(provider):
                    msg["content"] = self._teams.reference(msg["_team"]) if self._teams is not None else compact.team_text(msg)
            elif secrets and not (rid == run_id and msg.get("role") == "assistant"):
                # Not what the model has written in this run. It has not been shown a secret, so that can only be a
                # guess, and the sender could have made it repeat a list of them and say which one is hidden.
                msg = team_tools.mask_message(msg, secrets)
            prepared.append(msg)
        prepared = compact.sanitize(prepared)
        shots, with_user_images = select_images(prepared, provider.vision, provider.context_tokens)
        self._fit_request_bytes(prepared, shots, with_user_images, skip)
        out: list[dict] = [{"role": "system", "content": team_tools.mask_whole(system_prompt, secrets)}]
        pending_images: list[dict] = []

        def note_sent(key: tuple, tokens: int) -> None:
            if sent is not None:
                sent.append({"key": key, "tokens": tokens})

        def flush_images() -> None:
            if not pending_images:
                return
            tools = list(dict.fromkeys(p["tool"] for p in pending_images))
            what = "Screenshot(s)" if all(t in SCREEN_TOOLS or t == "screenshot" for t in tools) else "Image(s)"
            parts: list[dict] = [{"type": "text", "text": "%s from the tool call(s) above: %s."
                                  % (what, ", ".join(p["tool"] for p in pending_images))}]
            parts += [{"type": "image_url", "image_url": {"url": p["url"]}} for p in pending_images]
            out.append({"role": "user", "content": parts})
            pending_images.clear()

        for index, msg in enumerate(prepared):
            role = msg.get("role")
            if role != "tool":
                flush_images()
            clean = {k: v for k, v in msg.items() if not k.startswith("_")}
            if role == "tool" and msg.get("_image_msg"):
                viewed = msg.get("_tool") == "image_view"
                key = ("tool", msg.get("_image_msg"))
                refused = msg.get("_image_bad") or skip.get(key)
                if refused:
                    url, problem = None, str(refused)
                else:
                    url, problem = self._tool_image(msg, provider) if index in shots else (None, "")
                if url:
                    pending_images.append({"url": url, "tool": msg.get("_tool") or "screenshot"})
                    note_sent(key, compact.IMAGE_TOKENS)
                elif problem:
                    clean["content"] = str(clean.get("content") or "") + IMAGE_REFUSED_NOTE % problem
                elif provider.vision:
                    clean["content"] = str(clean.get("content") or "") + (VIEW_OLD_NOTE if viewed else OLD_IMAGE_NOTE)
                else:
                    clean["content"] = str(clean.get("content") or "") + (VIEW_NO_VISION_NOTE if viewed else NO_VISION_NOTE)
            refs = _image_refs(msg) if role in ("user", "tool") else []
            if refs:
                # Pictures the user attached: to this message, or to the answer a tool call
                # (ask_user / request_human) returned. The text always says they exist, so the
                # message is never empty whatever happens to the pictures themselves.
                text = str(clean.get("content") or "").strip() or "(The user sent images without text.)"
                urls: list[str] = []
                if index in with_user_images:
                    keep = with_user_images[index]
                    for number, ref in enumerate(refs[:keep], 1):
                        key = ("user", ref.get("id"))
                        refused = ref.get("bad") or skip.get(key)
                        url, problem = (None, str(refused)) if refused else self._user_image(ref, provider)
                        if url:
                            urls.append(url)
                            note_sent(key, _ref_tokens(ref))
                        else:
                            text += USER_IMAGE_REFUSED % (number, problem)
                    if keep < len(refs):
                        text += USER_IMAGES_PARTIAL % (keep, len(refs)) if keep else USER_IMAGES_NO_ROOM
                else:
                    text += USER_IMAGES_OLD if provider.vision else USER_IMAGES_NO_VISION
                if role == "tool":
                    clean["content"] = text
                    pending_images.extend({"url": url, "tool": msg.get("_tool") or "ask_user"} for url in urls)
                elif urls:
                    clean["content"] = [{"type": "text", "text": text}] + [
                        {"type": "image_url", "image_url": {"url": url}} for url in urls]
                else:
                    clean["content"] = text
            if clean.get("role") == "user" and len(out) > 1 and out[-1].get("role") == "user":
                # Never two user messages in a row (some servers insist on alternating turns),
                # whether they are plain text or text with pictures.
                out[-1] = dict(out[-1], content=_join_user_content(out[-1].get("content"), clean.get("content")))
                continue
            out.append(clean)
        flush_images()
        return out

    def _secrets_to_hide(self, program_id: int) -> team_tools.Secrets:
        """In a run that another program's question has started, the model does not get to see the program's
        secrets: also not in a copy of the file, or where an earlier run has printed them."""
        return team_tools.secrets_of(self.ctx.db, program_id) if self._looks_only(program_id) else team_tools.Secrets()

    def _looks_only(self, program_id: int) -> bool:
        """Is this a run that another program's question has started?"""
        state = self._states.get(program_id)
        return self._teams is not None and state is not None and self._teams.read_only(state.team)

    def _count_call(self, program_id: int) -> None:
        """One call of the model counts, whatever it is for and however it ends."""
        state = self._states.get(program_id)
        if self._teams is not None and state is not None:
            self._teams.count_call(state.team)

    @staticmethod
    def _data_url(data: bytes, provider: ProviderConfig) -> tuple[str | None, str]:
        """``(data URL, "")`` for a stored picture, or ``(None, why not)``. The type comes from
        the bytes; what the provider's API is documented to reject is never sent."""
        mime = imagelib.sniff(data)
        if not mime:
            return None, "it is not a PNG, JPEG, GIF or WebP image"
        width, height = imagelib.dimensions(data) or (None, None)
        problem = attachments.provider_problem(provider.protocol, len(data), width, height)
        if problem:
            return None, problem
        # Tool pictures come from programd, which runs as the program: its word that a file is a whole
        # picture is not taken (both checks are bounded, see cybertron_common.images).
        wrong = imagelib.damage(data)
        if wrong:
            return None, "the file is damaged or incomplete (%s)" % wrong
        return "data:%s;base64,%s" % (mime, base64.b64encode(data).decode("ascii")), ""

    def _fit_request_bytes(self, messages: list[dict], shots: set[int], users: dict[int, int],
                           skip: dict) -> None:
        """Keep the pictures of one request within REQUEST_IMAGE_BYTES: newest first, the ones
        that no longer fit are added to ``skip`` (the model reads why)."""
        db = self.ctx.db
        total = 0
        full = False                    # once one does not fit, nothing older is sent either
        for index in sorted(set(shots) | set(users), reverse=True):
            msg = messages[index]
            keys: list[tuple] = []
            if index in shots:
                keys.append(("tool", msg.get("_image_msg")))
            keys += [("user", ref.get("id")) for ref in _image_refs(msg)[:users.get(index, 0)] if not ref.get("bad")]
            for key in keys:
                if key in skip:
                    continue
                row = (db.one("SELECT LENGTH(image) AS n FROM messages WHERE id=?", (key[1],)) if key[0] == "tool"
                       else db.one("SELECT LENGTH(data) AS n FROM message_images WHERE id=?", (key[1],)))
                size = int((row or {}).get("n") or 0)
                if full or (total and total + size > REQUEST_IMAGE_BYTES):
                    full = True
                    skip[key] = TOO_MUCH_IMAGE_DATA
                else:
                    total += size

    def _tool_image(self, msg: dict, provider: ProviderConfig) -> tuple[str | None, str]:
        row = self.ctx.db.one("SELECT image FROM messages WHERE id=?", (msg.get("_image_msg"),))
        if row is None or not row.get("image"):
            return None, ""
        return self._data_url(bytes(row["image"]), provider)

    def _user_image(self, ref: dict, provider: ProviderConfig) -> tuple[str | None, str]:
        row = self.ctx.db.one("SELECT data FROM message_images WHERE id=?", (ref.get("id"),))
        if row is None or not row.get("data"):
            return None, "it is no longer stored"
        return self._data_url(bytes(row["data"]), provider)

    @staticmethod
    def _provider_key(provider: ProviderConfig) -> tuple:
        return (provider.id if provider.id is not None else provider.base_url, provider.base_url)

    def _model_key(self, provider: ProviderConfig, model: str) -> tuple:
        """Identity of "this model as this provider row currently reaches it". One provider row
        (OpenRouter, LiteLLM…) can serve models with opposite rules, and a changed base URL or
        extra_body can change the rules, so all of them are part of the key."""
        extra = json.dumps(provider.extra_body, sort_keys=True, default=str)
        return self._provider_key(provider) + (model, extra)

    async def _model_step(self, state: _ProgramState, client: LLMClient, provider: ProviderConfig, model: str,
                          system_prompt: str, run_id: int, streamer: _Streamer) -> LLMResult:
        """One model call for the run, recovering once from "the prompt does not fit" and once
        from "a picture in this request is not acceptable".

        The budget in ``_compact_if_needed`` rests on an estimate; text that tokenises densely
        (CJK, JSON, URLs) or a context size that does not match the server can still overflow.
        Without recovery the oversized transcript would be re-sent, and rejected, on every later
        run. So: remember that the estimate was too low, compact for real, try again.

        Pictures are the same kind of trap: nothing here can decode one, so a file that passes
        every container check can still be refused by the provider, and it would be re-sent with
        every later request (see ``_without_new_pictures``).
        """
        program_id = state.program_id
        skip: dict = {}

        def call() -> Any:
            return self._interruptible(state, self._chat(client, provider, model, system_prompt, program_id, run_id,
                                                         streamer.on_delta, skip))
        try:
            return await call()
        except LLMError as exc:
            if streamer.mid is not None:
                raise
            if not is_context_overflow(exc):
                return await self._without_new_pictures(state, run_id, exc, call, skip)
            log.warning("program %s: provider says the request exceeds the context (%s); condensing and retrying",
                        program_id, exc)
            self._note_overflow(provider, model, getattr(exc, "request_estimate", 0))
            first_error = str(exc)
        await self._compact_if_needed(state, client, provider, model, system_prompt, run_id, force=True)
        await self._set_status(state, "working", "thinking")
        try:
            return await call()
        except LLMError as exc:
            if not is_context_overflow(exc):
                if streamer.mid is not None:
                    raise
                return await self._without_new_pictures(state, run_id, exc, call, skip)
            raise _RunError(
                "The conversation does not fit this model's context window, even after condensing it. Check "
                "that the provider's context size and max output tokens match the model, or reset the "
                "conversation. (The provider said: %s)" % " ".join(first_error.split())[:300]) from exc

    async def _without_new_pictures(self, state: _ProgramState, run_id: int, exc: LLMError, call: Any,
                                    skip: dict) -> LLMResult:
        """The provider refused a request (``exc``) outright. If it carried pictures that no
        request has succeeded with yet, try once more without them; when that works they were
        the reason, and they are marked in the transcript so that no later request sends them
        again (the model reads a note instead, the user is told). Otherwise ``exc`` stands."""
        suspects = [key for key in getattr(exc, "request_images", ()) if key not in state.images_ok]
        if not suspects or exc.status not in IMAGE_REFUSAL_STATUS:
            raise exc
        said = " ".join(str(exc).split())[:300]
        log.warning("program %s: the provider refused a request with %d new picture(s) (%s); retrying without them",
                    state.program_id, len(suspects), said)
        skip.update({key: PROVIDER_REFUSED_IMAGE for key in suspects})
        try:
            result = await call()
        except LLMError:
            raise exc                   # not the pictures: report what the provider said first
        self._mark_bad_images(state.program_id, set(suspects), PROVIDER_REFUSED_IMAGE)
        one = len(suspects) == 1
        self._add_message(state.program_id, run_id, "system", "notice", source="system", content=IMAGES_LEFT_OUT % (
            "a new picture was" if one else "%d new pictures were" % len(suspects), said,
            "it" if one else "them", "it is" if one else "they are"))
        return result

    def _mark_bad_images(self, program_id: int, keys: set, reason: str) -> None:
        """Record in the transcript that these pictures must not be sent to a model again."""
        db = self.ctx.db
        with db.tx():
            for hid, _, original in self._hist_rows(program_id):
                msg = dict(original)
                changed = False
                if msg.get("_image_msg") and ("tool", msg["_image_msg"]) in keys and not msg.get("_image_bad"):
                    msg["_image_bad"] = reason
                    changed = True
                if isinstance(msg.get("_images"), list):
                    refs = []
                    for ref in msg["_images"]:
                        if isinstance(ref, dict) and ("user", ref.get("id")) in keys and not ref.get("bad"):
                            ref = dict(ref, bad=reason)
                            changed = True
                        refs.append(ref)
                    msg["_images"] = refs
                if changed:
                    db.x("UPDATE history SET msg=? WHERE id=?", (_dumps(msg), hid))

    def _note_overflow(self, provider: ProviderConfig, model: str, estimate: int) -> None:
        """The provider rejected a request we estimated at ``estimate`` tokens: the real count
        was above what the context leaves for the prompt, so the estimate is off by at least that
        factor. Raising the ratio makes ordinary compaction start early enough from now on."""
        key = self._model_key(provider, model)
        old = self._token_ratio.get(key, 1.0)
        room = provider.context_tokens - min(provider.max_output_tokens or compact.DEFAULT_OUTPUT_RESERVE,
                                             provider.context_tokens // 2)
        seen = 1.1 * room / estimate if estimate > 0 else old * 1.5
        self._token_ratio[key] = compact.clamp_ratio(max(old * 1.25, seen))

    def _calibrate(self, key: tuple, estimate: int, usage: dict | None) -> None:
        """Learn real tokens per estimated token from the provider's own count of the prompt."""
        try:
            real = int((usage or {}).get("prompt_tokens") or 0)
        except (TypeError, ValueError):
            return
        if real <= 0 or estimate < CALIBRATE_MIN_TOKENS:
            return                      # no usage reported / too small to say anything
        seen = compact.clamp_ratio(real / estimate)
        old = self._token_ratio.get(key, 1.0)
        # Up at once (an overflow costs a failed request), down slowly (one sparse prompt proves little).
        self._token_ratio[key] = seen if seen >= old else compact.clamp_ratio(old * 0.7 + seen * 0.3)

    async def _chat(self, client: LLMClient, provider: ProviderConfig, model: str, system_prompt: str,
                    program_id: int, run_id: int, on_delta: Any, skip: dict | None = None) -> LLMResult:
        """One model call. Handles the provider-specific rules about echoing reasoning_content.

        DeepSeek's thinking mode requires earlier ``reasoning_content`` to be sent back once tools
        are involved; other servers reject the field. We start by sending everything we have
        ("all"). When a provider answers HTTP 400/422 *about that field* we move towards "run"
        (the SPEC rule: only this run's tool-calling messages) and "none" if it rejects it, or
        back towards "all" if it says the field is missing, trying each mode at most once per
        call. A mode is remembered (per provider row + model) only once a request succeeded with
        it, so a stray error cannot pin a provider to a mode that never worked.
        """
        key = self._model_key(provider, model)
        mode = self._reasoning_mode.get(key, "all")
        tried = {mode}
        while True:
            pictures: list[dict] = []
            messages = self._build_messages(system_prompt, program_id, run_id, provider, mode, skip, pictures)
            offered = self._toolset(program_id)
            # estimate_tokens counts every picture as compact.IMAGE_TOKENS; a user's picture is
            # budgeted at its own cost (_compact_if_needed), and what the provider's count is
            # compared with has to use the same figure, or pictures would pass for dense text.
            estimate = (compact.estimate_tokens(messages) + offered.tokens
                        + sum(p["tokens"] - compact.IMAGE_TOKENS for p in pictures))
            self._count_call(program_id)
            try:
                result = await self._timed_call(client.chat(messages, tools=offered.tools, model=model, on_delta=on_delta),
                                                provider, model, program_id, run_id, "step", estimate)
            except LLMError as exc:
                exc.request_estimate = estimate  # type: ignore[attr-defined]
                exc.request_images = [p["key"] for p in pictures]  # type: ignore[attr-defined]
                nxt = reasoning_fallback(exc, mode, tried)
                if nxt is None:
                    raise
                log.info("provider %s / %s: reasoning_content mode '%s' was refused; trying '%s'",
                         provider.name or key[0], model, mode, nxt)
                mode = nxt
                tried.add(mode)
                continue
            if self._reasoning_mode.get(key, "all") != mode:
                self._reasoning_mode[key] = mode
            self._calibrate(key, estimate, result.usage)
            state = self._states.get(program_id)
            if state is not None:
                state.images_ok.update(p["key"] for p in pictures)
            if (result.finish_reason or "").lower() in _CONTEXT_FINISH:
                # A 200 that says what an overflow 400 says: the window is smaller than the budget
                # assumed (a context size set too high, or an estimate that runs low).
                self._note_overflow(provider, model, estimate)
            return result

    async def _timed_call(self, call: Any, provider: ProviderConfig, model: str, program_id: int, run_id: int,
                          purpose: str, estimate: int) -> LLMResult:
        """One request to a model, with what the flight recorder wants to know about it."""
        facts = {"run_id": run_id, "program_id": program_id, "provider_id": provider.id, "provider": provider.name,
                 "model": model, "purpose": purpose, "estimate": estimate}
        began = time.monotonic()
        try:
            result = await call
        except BaseException as exc:
            self._note("model_call", ms=int((time.monotonic() - began) * 1000), usage={}, status=(
                "error" if isinstance(exc, Exception) else "cancelled"), error=str(exc), **facts)
            raise
        self._note("model_call", ms=int((time.monotonic() - began) * 1000), usage=result.usage or {}, status="ok",
                   error="", content=result.content or "", tools=[c.get("name") for c in result.tool_calls], **facts)
        return result

    async def _model_allowed(self, state: _ProgramState, program: dict, provider: ProviderConfig, model: str, run_id: int,
                             source: str, system_prompt: str) -> None:
        """A rule can want a question before a run costs more (admin/rules.py). Ends the run when the answer is no."""
        if self._admin is None:
            return

        def size() -> int:
            return (compact.estimate_tokens(system_prompt) + self._toolset(state.program_id).tokens
                    + compact.estimate_tokens([m for _, _, m in self._hist_rows(state.program_id)]))
        verdict = await self._interruptible(state, self._admin.before_model(program, state.info, provider, model, size))
        if not verdict.action:
            return
        why = verdict.text
        if verdict.action == "ask":
            tool = {"call_id": "model-%d-%d" % (run_id, time.time_ns()), "name": MODEL_CALL, "args": {"model": model},
                    "has_image": False, "rule": {"text": verdict.text}}
            decision, mid = await self._decision(state, run_id, MODEL_CALL, tool["args"], tool, source)
            approved = decision == "approved"
            tool.update(status="ok" if approved else "denied", result="Allowed to go on." if approved else DENIED_RESULT)
            self._update_message(mid, tool=tool)
            if approved:
                self._admin.model_approved(state.info, verdict)
                return
            why = "Stopped, because you did not allow this run to go on. " + verdict.text
        state.stop_reason = why
        raise _Stop()

    def _record_assistant(self, program_id: int, run_id: int, result: LLMResult) -> list[dict]:
        """Append the assistant turn to history. Returns normalised tool calls."""
        calls: list[dict] = []
        seen: set[str] = set()
        for index, raw in enumerate(result.tool_calls):
            call_id = raw["id"]
            if call_id in seen:
                call_id = "%s_%d" % (call_id, index)
            seen.add(call_id)
            text = _well_formed(raw.get("arguments") or "{}")
            args: Any
            parse_error = ""
            truncated = False
            try:
                args = _well_formed(json.loads(text))
                if args is None:
                    args = {}
                if not isinstance(args, dict):
                    parse_error = "Tool arguments must be a JSON object, got %s." % type(args).__name__
                    args = {}
            except (ValueError, RecursionError) as exc:        # the latter: thousands of brackets in each other
                if (result.finish_reason or "").lower() in _CONTEXT_FINISH:
                    parse_error, truncated = CONTEXT_CALL, True
                elif (result.finish_reason or "").lower() in _TRUNCATED_FINISH:
                    # Not a JSON mistake: the output limit cut the call short. Saying "invalid
                    # JSON, call again" would make the model send the same oversized call.
                    parse_error, truncated = TRUNCATED_CALL, True
                else:
                    parse_error = "Tool arguments were not valid JSON (%s). Raw text: %s" % (exc, text[:500])
                args = {}
            calls.append({"id": call_id, "name": raw["name"], "args": args, "parse_error": parse_error,
                          "truncated": truncated,
                          # What goes back to the provider must itself be valid JSON.
                          "arguments": text if not parse_error else "{}"})
        content = result.content or ""
        if not calls and not content.strip():
            return calls
        msg: dict = {"role": "assistant", "content": content}
        if result.reasoning_native and result.reasoning:
            msg["reasoning_content"] = result.reasoning
        if calls:
            msg["tool_calls"] = [{"id": c["id"], "type": "function",
                                  "function": {"name": c["name"], "arguments": c["arguments"]}} for c in calls]
        self._hist_add(program_id, run_id, msg)
        return calls

    async def _compact_if_needed(self, state: _ProgramState, client: LLMClient, provider: ProviderConfig,
                                 model: str, system_prompt: str, run_id: int, force: bool = False) -> None:
        """Keep the transcript within the model's context (SPEC 4.7 "Context").

        The budget leaves room for the answer (``max_output_tokens`` is sent as ``max_tokens`` and
        counts against the window) and is scaled by what this model's real token counts have
        shown about the chars/3.5 estimate. ``force`` = the provider just refused the request as
        too long: compact no matter what the estimate says.
        """
        rows = self._hist_rows(state.program_id)
        messages = [m for _, _, m in rows]
        overhead = compact.estimate_tokens(system_prompt) + self._toolset(state.program_id).tokens
        # Pictures ride along with the request rather than living in a message body: what the
        # current policy would attach (select_images) is counted as fixed overhead. A message
        # that is summarised away takes its pictures out of the transcript with it.
        shots, with_user_images = select_images(messages, provider.vision, provider.context_tokens)
        overhead += compact.IMAGE_TOKENS * len(shots)
        overhead += sum(_ref_tokens(ref) for i, keep in with_user_images.items()
                        for ref in _image_refs(messages[i])[:keep] if not ref.get("bad"))
        reserve = provider.max_output_tokens or compact.DEFAULT_OUTPUT_RESERVE
        ratio = self._token_ratio.get(self._model_key(provider, model), 1.0)
        if not force and not compact.needs_compaction(messages, provider.context_tokens, overhead, reserve, ratio):
            return
        await self._set_status(state, "working", "condensing earlier conversation")

        async def summarize(request: list[dict]) -> str:
            # Claude models that always think spend part of the limit before the summary starts.
            cap = 8000 if provider.protocol == "anthropic" else 2000
            self._count_call(state.program_id)
            reply = await self._timed_call(
                client.chat(request, model=model, max_tokens=min(provider.max_output_tokens or cap, cap)),
                provider, model, state.program_id, run_id, "condense", compact.estimate_tokens(request))
            return reply.content

        secrets = self._secrets_to_hide(state.program_id)
        new, action = await self._interruptible(
            state, compact.compact(messages, provider.context_tokens, summarize, overhead, force=force,
                                   reserve_tokens=reserve, ratio=ratio,
                                   hide=(lambda msg: team_tools.mask_message(msg, secrets)) if secrets else None))
        if action == "none":
            return
        db = self.ctx.db
        with db.tx():
            if action == "clipped":
                for (hid, _, old), fresh in zip(rows, new):
                    if fresh is not old:
                        db.x("UPDATE history SET msg=? WHERE id=?", (_dumps(fresh), hid))
            else:
                tail_len = len(new) - 1
                split = len(rows) - tail_len
                for hid, _, _ in rows[:split - 1]:
                    db.x("DELETE FROM history WHERE id=?", (hid,))
                db.x("UPDATE history SET msg=? WHERE id=?", (_dumps(new[0]), rows[split - 1][0]))
                for (hid, _, old), fresh in zip(rows[split:], new[1:]):
                    if fresh is not old:
                        db.x("UPDATE history SET msg=? WHERE id=?", (_dumps(fresh), hid))
        if action == "summarized":
            self._add_message(state.program_id, run_id, "system", "notice", source="system",
                              content="Earlier conversation was condensed to fit the model's context window.")
        if compact.truncated_count(new) > compact.truncated_count(messages):
            self._add_message(state.program_id, run_id, "system", "notice", source="system", content=(
                "Some very long messages were shortened in the model's view of the conversation, because "
                "they did not fit its context window."))

    # ------------------------------------------------------------------------------------
    # tools
    # ------------------------------------------------------------------------------------
    def _tool_result(self, program_id: int, run_id: int, call: dict, text: str, image_mid: int | None = None,
                     image_mime: str = "", attached: list[dict] | None = None, found: dict | None = None) -> None:
        msg = {"role": "tool", "tool_call_id": call["id"], "content": text if text.strip() else "(no output)",
               "_tool": call["name"]}
        if found:
            msg["_team"] = found                # which messages of other programs are in it
        if image_mid is not None:
            msg["_image_msg"] = image_mid
            msg["_image_mime"] = image_mime or "image/png"
        if attached:
            msg["_images"] = attached           # pictures the user attached to their answer
        self._hist_add(program_id, run_id, msg)

    def _quick_result(self, program_id: int, run_id: int, call: dict, source: str, status: str, text: str,
                      mid: int | None = None, tool: dict | None = None) -> None:
        """Record a call that finished without running (bad args, refused, denied…)."""
        tool = dict(tool or {"call_id": call["id"], "name": call["name"], "args": call["args"], "has_image": False})
        tool.update(status=status, result=clip_result(text))
        if mid is None:
            self._add_message(program_id, run_id, "tool", "tool_call", tool=tool, source=source)
        else:
            self._update_message(mid, tool=tool)
        self._tool_result(program_id, run_id, call, text)
        self._note("tool", run_id=run_id, program_id=program_id, name=call["name"], args=call["args"], status=status,
                   result=text, ms=0, ran=False, message_id=mid, rule=tool.get("rule"))

    async def _do_tool(self, state: _ProgramState, program: dict, provider: ProviderConfig, run_id: int,
                       call: dict, source: str) -> None:
        try:
            await self._do_one_tool(state, program, provider, run_id, call, source)
        finally:
            if call["name"] in hostgpu.TOOLS and self._gpu is not None:
                self._gpu.tools.discard(state.program_id)       # the copy of a dataset, however this ended

    async def _do_one_tool(self, state: _ProgramState, program: dict, provider: ProviderConfig, run_id: int,
                           call: dict, source: str) -> None:
        program_id = state.program_id
        name, args = call["name"], call["args"]
        if state.stop_requested or self.kill:
            raise _Stop()
        if call["parse_error"]:
            self._quick_result(program_id, run_id, call, source, "error",
                               call["parse_error"] + ("" if call.get("truncated") else BAD_JSON_RETRY))
            return
        offered = self._toolset(program_id)
        if name not in offered.names:
            self._quick_result(program_id, run_id, call, source, "error",
                               "Unknown tool '%s'. Available tools: %s." % (name, ", ".join(sorted(offered.names))))
            return
        refused = self._refused_here(state, name, args) or self._gpu_refused(state, name, source, args)
        if refused:
            self._quick_result(program_id, run_id, call, source, "error", refused)
            return
        mcp_ref = offered.mcp.get(name)
        if name == "ask_user":
            await self._ask_user(state, run_id, call, source)
            return
        if name == "request_human":
            await self._request_human(state, run_id, call, source)
            return
        tool = {"call_id": call["id"], "name": name, "args": args, "status": "running", "result": "",
                "has_image": False}
        if name in SCREEN_TOOLS and state.control == "user":
            self._quick_result(program_id, run_id, call, source, "error", HUMAN_HAS_CONTROL, tool=tool)
            return
        program = self._program(program_id) or program          # allowed_tools may have changed during this run
        if name == outside.CARD_TOOL:
            args, refused = outside.check_card(args)
            if refused:
                self._quick_result(program_id, run_id, call, source, "error", refused, tool=tool)
                return
            tool["args"] = args                 # what the user reads is what is approved
        program = await self._with_reach(state, program, name)
        slug = program["slug"]
        checker = getattr(getattr(self.ctx, "mcp", None), "changed_tool", None) if mcp_ref is not None else None
        if checker is not None:
            # A tool whose definition changed during this run: not even an approval request.
            blocked = checker(program_id, mcp_ref)
            if isinstance(blocked, str) and blocked:
                self._quick_result(program_id, run_id, call, source, "error", blocked, tool=tool)
                return
        request: secret_requests.Plan | None = None
        if name == secret_requests.NAME:
            try:
                request = secret_requests.plan(self.ctx, program_id, args)     # the user is only asked about what can be sent
            except secret_requests.RequestRefused as exc:
                self._quick_result(program_id, run_id, call, source, "error", str(exc), tool=tool)
                return
        mid: int | None = None
        teams, team = self._teams, state.team
        origin = teams.origin(team, name) if teams is not None else None
        if origin is not None:
            tool["origin"] = origin             # which programs are behind it: for the approval and the chat
        allowed: tuple[int, str] | None = None  # who gets the message that the user is asked about
        gpu = self._gpu if name in hostgpu.TOOLS else None
        verdict = None
        if self._admin is not None:
            verdict = await self._interruptible(state, self._admin.before_tool(program, state.info, name, args, mcp_ref))
            if verdict.action == "block":
                tool["rule"] = {"text": verdict.text}
                self._quick_result(program_id, run_id, call, source, "denied", verdict.text, tool=tool)
                return
            if verdict.action == "ask":
                tool["rule"] = {"text": verdict.text}       # shown on the card; "always allow" is then refused
        if (verdict is not None and verdict.action == "ask") or needs_approval(program, request.grant if request is not None else name, args):
            if name in team_tools.ASKING_TOOLS:
                refused, args, receiver, allowed = teams.rehearse(team, name, args)
                if refused:
                    self._quick_result(program_id, run_id, call, source, "error", refused, tool=tool)
                    return
                tool.update(args=args, to=receiver)
            if gpu is not None and name in hostgpu.ASKING_TOOLS:
                await self._set_status(state, "working", tool_summary(name, self._redactor(program_id).value(args)))     # before it is cut
                try:
                    tool["gpu"] = (await self._interruptible(state, gpu.tools.prepare(program, name, args))).card
                except ApiError as exc:
                    self._quick_result(program_id, run_id, call, source, "error", exc.message, tool=tool)
                    return
                # What ends open questions may have done so just before this one is there.
                if refused := gpu.tools.refused(self._program(program_id) or {}, name):
                    self._quick_result(program_id, run_id, call, source, "error", refused, tool=tool)
                    return
            if not outside.can_always(program, name, args):
                tool["can_always"] = False      # the page then has no such button; resolve_approval refuses it as well
            decision, mid = await self._decision(state, run_id, name, args, tool, source, request.grant if request is not None else None)
            if decision != "approved":
                text = DENIED_RESULT if decision == "denied" else "The approval request expired without an answer."
                if gpu is not None:
                    gpu.tools.denied(program, decision)
                self._quick_result(program_id, run_id, call, source, "denied", text, mid=mid, tool=tool)
                await self._set_status(state, "working", "thinking")
                return
            if name in SCREEN_TOOLS and state.control == "user":
                self._quick_result(program_id, run_id, call, source, "error", HUMAN_HAS_CONTROL, mid=mid, tool=tool)
                return
            if self._admin is not None:
                # A rule may have been added, or a link may lead somewhere else, while the card was waiting.
                verdict = await self._interruptible(state, self._admin.before_tool(program, state.info, name, args, mcp_ref))
                if verdict.action == "block":
                    tool["rule"] = {"text": verdict.text}
                    self._quick_result(program_id, run_id, call, source, "denied", verdict.text, mid=mid, tool=tool)
                    return
        if self._admin is not None:
            warning = await self._interruptible(state, self._admin.before_execute(program, state.info, name, args, mcp_ref))
            if warning and not state.info.get("warned"):
                state.info["warned"] = True
                self._add_message(program_id, run_id, "system", "notice", source="system", content=warning)
        began = time.monotonic()
        tool["status"] = "running"
        if mid is None:
            mid = self._add_message(program_id, run_id, "tool", "tool_call", tool=tool, source=source)["id"]
        else:
            self._update_message(mid, tool=tool)
        await self._set_status(state, "working", tool_summary(name, self._redactor(state.program_id).value(args)))    # before it is cut
        behind = _behind(origin)
        if name in team_tools.TEAM_TOOL_NAMES or gpu is not None:
            pass                                # team_messages.py and gpu_tools.py write the entries, without any text
        elif mcp_ref is not None:
            # Server and tool only: arguments can carry whatever the model was given.
            self._audit("program:%s" % slug, "tool.mcp", {"server": mcp_ref.resource_name, "tool": mcp_ref.tool,
                                                      "name": name, "arg_keys": sorted(map(str, args))[:40],
                                                      "run_id": run_id, **behind})
        elif request is not None:
            self._audit("program:%s" % slug, "tool." + name, {**behind, **secret_requests.audit_entry(request), "run_id": run_id})
        else:
            self._audit("program:%s" % slug, "tool." + name, {**behind, "args": args, "run_id": run_id})
        try:
            if name in team_tools.TEAM_TOOL_NAMES:
                # A quarter of the context, at two characters a token: dense text must fit too.
                result = await self._interruptible(state, teams.execute(team, name, args, provider.context_tokens // 4 * 2, allowed))
            elif gpu is not None:
                program = self._program(program_id) or program      # the switch may have changed while the user was asked
                result = await self._interruptible(state, gpu.tools.execute(program, name, args, tool.get("approval_id")))
            elif self._admin is not None and name in admin_machines.TOOL_NAMES:
                result = await self._interruptible(state, self._admin.machines.execute(program, name, args))
            elif name == outside.CARD_TOOL:
                result = {"ok": True, "text": outside.CARD_APPROVED % args["action"]}
            elif name in SERVER_TOOL_NAMES:
                secrets = self._secrets_to_hide(program_id)
                result = await self._interruptible(state, self.server_tools.execute(
                    program, name, args, (lambda text: team_tools.mask(text, secrets)) if secrets else None))
            elif request is not None:
                try:
                    result = await self._interruptible(state, secret_requests.send(self.ctx, program, request))
                except secret_requests.RequestRefused as exc:
                    result = {"ok": False, "text": str(exc)}
            elif mcp_ref is not None:
                # Runs in this process (HTTP) or through programd (stdio); the manager applies the
                # server's own timeout and never raises for a failing server.
                result = await self._interruptible(state, self.ctx.mcp.call(program, mcp_ref, args))
            else:
                timeout, filled = tool_timeout(name, args), self._filled_in(program_id, name, args)
                if self._cannot_be_written(name, filled):       # once more: an approval can take a day
                    result = {"ok": False, "text": EDIT_THE_REST}
                else:
                    state.current_call = (slug, call["id"])
                    state.current_tool = name
                    result = await self._interruptible(state, asyncio.wait_for(_maybe_await(self.ctx.programd.call_tool(
                        slug, call["id"], name, outside.sent_args(program, name, filled, "approval_id" in tool), timeout)), timeout + 30))
        except _Stop:
            tool.update(status="cancelled", result=state.stop_reason or CANCELLED_RESULT)
            self._update_message(mid, tool=tool)
            self._note("tool", run_id=run_id, program_id=program_id, name=name, args=args, status="cancelled", result="",
                       ms=int((time.monotonic() - began) * 1000), ran=True, message_id=mid, rule=tool.get("rule"))
            raise
        except asyncio.TimeoutError:
            stopped = False
            with contextlib.suppress(Exception):
                stopped = await asyncio.wait_for(self._cancel_call(slug, call["id"]), 5)
            result = {"ok": False, "text": "Tool %s timed out%s" % (
                name, " and was cancelled." if stopped else
                "; the tool daemon did not confirm that it was stopped, so it may still be running.")}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("tool %s for %s failed: %s", name, slug, exc)
            result = {"ok": False, "text": "Tool %s could not run: %s. The desktop or its tool daemon may be "
                                           "stopped." % (name, exc)}
        finally:
            state.current_call = None
            state.current_tool = ""
        if not isinstance(result, dict):
            result = {"ok": False, "text": "Tool %s returned a malformed result." % name}
        ok = bool(result.get("ok"))
        text = str(result.get("text") or "")
        if state.control_cancelled == call["id"]:
            state.control_cancelled = ""
            meta = result.get("meta")
            if not ok and isinstance(meta, dict) and meta.get("cancelled"):
                text = "%s was interrupted before it finished. %s" % (name, HUMAN_HAS_CONTROL)
        if name in SCREEN_TOOLS and state.human_used:
            state.human_used = False
            text = HUMAN_USED_NOTE + text
        if not result.get("found"):         # before it is cut; what other programs wrote stays as it was sent
            red = self._redactor(program_id)
            text = (red.whole if self._looks_only(program_id) else red).text(text)
        image, mime = self._first_image(result.get("images"))
        tool.update(status="ok" if ok else "error", result=clip_result(text), has_image=image is not None)
        if result.get("team"):
            tool["team"] = result["team"]       # senders and numbers, because a long result is cut in the chat
        self._update_message(mid, tool=tool, image=image)
        self._note("tool", run_id=run_id, program_id=program_id, name=name, args=args, status=tool["status"], result=text,
                   ms=int((time.monotonic() - began) * 1000), ran=True, message_id=mid, rule=tool.get("rule"))
        if image is not None:
            self._prune_tool_images(state, len(image))
        self._tool_result(program_id, run_id, call, text, image_mid=mid if image is not None else None, image_mime=mime,
                          found=result.get("found"))
        storage = getattr(self.ctx, "storage", None)
        if storage is not None:
            storage.limit.step_done(program_id, run_id, mid)

    def _gpu_refused(self, state: _ProgramState, name: str, source: str, args: dict | None = None) -> str:
        """A question about the user's computer has to come from something the user has started: with many programs and
        routines, questions at any time would be answered without reading. A manager can also ask for a job for its unit in
        work that came from another program, as long as the user is at the beginning of it."""
        gpu = self._gpu if name in hostgpu.TOOLS else None
        if gpu is None:
            return ""
        teams = self._teams
        own = source == "user" and not (teams is not None and teams.protected(state.team))
        for_unit = name in hostgpu.QUEUED_TOOLS and bool((args or {}).get("unit")) and source in ("user", "team")
        if name in hostgpu.ASKING_TOOLS and (state.run_routines or not (own or for_unit and gpu_units.from_the_user(teams, state.team))):
            return gpu_tools.NOT_BY_ITSELF
        return gpu.tools.refused(self._program(state.program_id) or {}, name)

    async def _decision(self, state: _ProgramState, run_id: int, name: str, args: dict, tool: dict,
                        source: str, grant: str | None = None) -> tuple[str, int]:
        """Show an approval card and wait for the answer: ("approved" | "denied" | "expired", id of the card).
        ``grant``: what "always allow" stands for, when that is not the name of the tool."""
        program_id = state.program_id
        tool["status"] = "awaiting_approval"
        tool.setdefault("result", "")
        mid = self._add_message(program_id, run_id, "tool", "tool_call", tool=tool, source=source)["id"]
        approval_id = self.ctx.db.x(
            "INSERT INTO approvals(program_id, message_id, tool, args, status, created_at) VALUES(?,?,?,?,'pending',?)",
            (program_id, mid, name, _dumps(self._redactor(program_id).value(args)), now_iso()))
        tool["approval_id"] = approval_id
        self._update_message(mid, tool=tool)
        row = self.ctx.db.one("SELECT * FROM approvals WHERE id=?", (approval_id,))
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        state.approvals[approval_id] = future
        if grant is not None:
            state.grants[approval_id] = grant
        facts = {"run_id": run_id, "program_id": program_id, "approval_id": approval_id, "name": name, "args": args,
                 "rule": tool.get("rule")}
        self._note("approval", status="pending", ms=0, **facts)
        self._publish("approval.created", {"approval": self._approval(row)})
        await self._set_status(state, "waiting_approval", tool_summary(name, self._redactor(program_id).value(args)))
        began, decision = time.monotonic(), "cancelled"
        try:
            decision = await self._interruptible(state, asyncio.wait_for(future, APPROVAL_TTL_S))
        except asyncio.TimeoutError:
            decision = "expired"
            state.approvals.pop(approval_id, None)
            self.ctx.db.x("UPDATE approvals SET status='expired' WHERE id=?", (approval_id,))
            self._publish("approval.resolved", {"approval": self._approval(row, "expired")})
        finally:
            state.grants.pop(approval_id, None)
            if future.done() and not future.cancelled():
                state.approvals.pop(approval_id, None)
            self._note("approval", status=decision, ms=int((time.monotonic() - began) * 1000), **facts)
        return decision, mid

    def _filled_in(self, program_id: int, name: str, args: dict) -> dict:
        """The model is shown ``[secret NAME hidden]`` in place of a value. Where it types or writes exactly that, the
        value of the program's own variable takes its place again: a form can be filled in, and a file that was read
        and is written back keeps what it had. Nothing else sees it, also not the chat or an approval. What is left
        after that is refused (``_cannot_be_written``)."""
        if name not in FILL_IN_TOOLS or not _HIDDEN.search(_dumps(args)):
            return args
        guard = getattr(self.ctx, "guard", None)
        values = {**api_resources.program_variables(self.ctx, program_id), **(guard.named(program_id) if guard is not None else {})}
        known = {key: value for key, value in values.items() if value is not None}
        return {key: fill_in(value, known) if key in FILL_IN_ARGS else value for key, value in args.items()}

    @staticmethod
    def _cannot_be_written(name: str, filled: dict) -> bool:
        return name in FILL_IN_TOOLS and bool(_HIDDEN.search(_dumps(filled)))

    def _refused_here(self, state: _ProgramState, name: str, args: dict) -> str:
        """Why this run may not do what the program may do otherwise: because of what it has read from other
        programs, or because one of them has started it. From the database, whatever was offered."""
        teams, team = self._teams, state.team
        if name in SHELL_TOOLS and _HIDDEN.search(str(args.get("command") or "")):
            return USE_THE_NAME
        if self._cannot_be_written(name, self._filled_in(state.program_id, name, args)):
            return EDIT_THE_REST
        if (name in PASSING_ON_TOOLS or name.startswith(MCP_PREFIX)) and _HIDDEN.search(_dumps(args)):
            return LEAVE_IT_OUT
        if teams is None or team is None:
            return ""
        if teams.read_only(team):
            if name not in team_tools.READ_ONLY_TOOLS:
                return LOOK_ONLY_RESULT
            slug = (self._program(state.program_id) or {}).get("slug") or ""
            if any(team_messages.secrets_file(slug, value) for value in args.values()):
                return NO_SECRETS_RESULT
        if name == "memory_write" and teams.protected(team):
            return NO_MEMORY_RESULT
        return ""

    def _prune_tool_images(self, state: _ProgramState, added: int) -> None:
        """Keep the tool pictures stored for one program within TOOL_IMAGE_BUDGET_BYTES: the oldest
        go first, never the newest MAX_IMAGES_IN_REQUEST (the model is still shown those). The
        tool cards stay; they just have no picture any more. SQLite reuses the freed pages."""
        db = self.ctx.db
        program_id = state.program_id
        if state.image_bytes is None:
            row = db.one("SELECT COALESCE(SUM(LENGTH(image)), 0) AS n FROM messages WHERE program_id=? "
                         "AND image IS NOT NULL", (program_id,))
            state.image_bytes = int((row or {}).get("n") or 0)
        else:
            state.image_bytes += added
        if state.image_bytes <= TOOL_IMAGE_BUDGET_BYTES:
            return
        keep = {row["id"] for row in db.q("SELECT id FROM messages WHERE program_id=? AND image IS NOT NULL "
                                          "ORDER BY id DESC LIMIT ?", (program_id, MAX_IMAGES_IN_REQUEST))}
        dropped: list[int] = []
        while state.image_bytes > TOOL_IMAGE_BUDGET_BYTES:
            rows = [row for row in db.q("SELECT id, LENGTH(image) AS n FROM messages WHERE program_id=? AND image "
                                        "IS NOT NULL ORDER BY id LIMIT 100", (program_id,)) if row["id"] not in keep]
            if not rows:
                break
            with db.tx():
                for row in rows:
                    if state.image_bytes <= TOOL_IMAGE_BUDGET_BYTES:
                        break
                    storage_data.change(db, "pictures", row["id"], "", "")
                    state.image_bytes -= int(row["n"] or 0)
                    dropped.append(row["id"])
        for mid in dropped:
            message = self._message(mid)
            if message is not None:
                self._publish("message.updated", {"message": message})

    async def _cancel_call(self, slug: str, call_id: str) -> bool:
        """Ask programd to stop a call. True only when programd says it actually stopped something."""
        programd = self.ctx.programd
        detail = getattr(programd, "cancel_detail", None)
        if detail is not None:
            return bool((await _maybe_await(detail(slug, call_id))).get("cancelled"))
        await _maybe_await(programd.cancel(slug, call_id))
        return False

    @staticmethod
    def _first_image(images: Any) -> tuple[bytes | None, str]:
        for item in images if isinstance(images, list) else []:
            if not isinstance(item, dict) or not item.get("b64"):
                continue
            try:
                data = base64.b64decode(item["b64"], validate=False)
            except (ValueError, TypeError):
                continue
            if data:
                return data, str(item.get("mime") or "image/png")
        return None, ""

    async def _wait_for_user(self, state: _ProgramState, kind: str, detail: str) -> tuple[str, str, int | None]:
        """``(how, text, message id)``: how = "message" (the user's reply and its UI message),
        "control" (the desktop was handed back) or "nobody" (only in a run that another program has started:
        it waited long enough)."""
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        state.waiter, state.waiter_kind = future, kind
        await self._set_status(state, "waiting_user", detail)
        team = state.team
        hours = self._teams.user_wait_hours(team) if self._teams is not None else None
        since = time.monotonic()
        try:
            if hours is None:
                return await self._interruptible(state, future)
            # All the questions of a run together: it must not be able to wait for ever.
            return await self._interruptible(state, asyncio.wait_for(future, max(0.0, hours * 3600 - team.waited)))
        except asyncio.TimeoutError:
            return "nobody", NOBODY_RESULT % hours, None
        finally:
            state.waiter, state.waiter_kind = None, ""
            if team is not None:
                team.waited += time.monotonic() - since

    def _origin(self, state: _ProgramState) -> dict | None:
        """For a question: kept where a tool card has its own, because there is no column for it."""
        origin = self._teams.origin(state.team) if self._teams is not None else None
        return None if origin is None else {"origin": origin}

    async def _ask_user(self, state: _ProgramState, run_id: int, call: dict, source: str) -> None:
        program_id = state.program_id
        question = call["args"].get("question")
        if not isinstance(question, str) or not question.strip():
            self._quick_result(program_id, run_id, call, source, "error", "ask_user needs a non-empty 'question'.")
            return
        question = question.strip()
        self._add_message(program_id, run_id, "assistant", "question", content=question, source=source, tool=self._origin(state))
        self._audit("program:%s" % ((self._program(program_id) or {}).get("slug") or program_id), "tool.ask_user", {
            "question": question[:500], **_behind((self._origin(state) or {}).get("origin"))})
        # Always wait for an answer given after the question was shown. Whatever is queued was
        # written before the question existed (or by a routine) and is not consent to anything;
        # it stays queued and reaches the model as a normal message after this tool result.
        self._note("question", run_id=run_id, program_id=program_id, text=question, what="ask")
        _, answer, answer_mid = await self._wait_for_user(state, "ask", question)
        self._note("answer", run_id=run_id, program_id=program_id, text=answer, what="ask")
        self._tool_result(program_id, run_id, call, answer, attached=self._attached(answer_mid))
        await self._set_status(state, "working", "thinking")

    async def _request_human(self, state: _ProgramState, run_id: int, call: dict, source: str) -> None:
        program_id = state.program_id
        reason = call["args"].get("reason")
        if not isinstance(reason, str) or not reason.strip():
            self._quick_result(program_id, run_id, call, source, "error", "request_human needs a non-empty 'reason'.")
            return
        reason = reason.strip()
        self._add_message(program_id, run_id, "assistant", "question", source=source, content=(
            "**I need you at the desktop:** %s\n\nPress TAKE CONTROL, do this step, then HAND BACK — "
            "or reply here if you would rather not." % reason), tool=self._origin(state))
        self._audit("program:%s" % ((self._program(program_id) or {}).get("slug") or program_id), "tool.request_human", {
            "reason": reason[:500], **_behind((self._origin(state) or {}).get("origin"))})
        self._note("question", run_id=run_id, program_id=program_id, text=reason, what="human")
        how, text, answer_mid = await self._wait_for_user(state, "human", "Needs you at the desktop: " + reason)
        self._note("answer", run_id=run_id, program_id=program_id, text=text, what=how)
        if how == "control":
            state.human_used = False
            answer = ("The human used the desktop and handed control back. Take a fresh browser_snapshot or "
                      "desktop_screenshot before continuing — the screen has changed.")
        elif how == "nobody":
            answer = text
        else:
            answer = "The user replied instead of taking control: " + text
        self._tool_result(program_id, run_id, call, answer, attached=self._attached(answer_mid))
        await self._set_status(state, "working", "thinking")
