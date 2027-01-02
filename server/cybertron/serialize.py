"""Row -> API object conversion (SPEC 4.2). Secrets never pass through here unmasked."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

PROGRAM_COLORS = ("cyan", "orange", "green", "magenta", "yellow", "red")
OUTSIDE = "outside"         # a card before anything leaves Cybertron; stored as 'ask' + programs.outside_cards
APPROVAL_MODES = ("auto", "ask", OUTSIDE)
RESOURCE_KINDS = ("url", "ssh", "smb", "api", "database", "note", "mcp")
MCP_TRANSPORTS = ("http", "stdio")

# Columns of ``messages`` without the image blob; use this in SELECTs that feed message().
MESSAGE_COLUMNS = (
    "id, program_id, run_id, role, kind, content, reasoning, tool, source, created_at, "
    "(image IS NOT NULL) AS has_image, "
    "(SELECT COUNT(*) FROM message_images WHERE message_images.message_id = messages.id) AS image_count"
)
# Columns of ``message_images`` without the blob; feeds message_image().
MESSAGE_IMAGE_COLUMNS = "id, message_id, position, mime, name, path, size, width, height, (data IS NULL) AS removed"


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def now_iso_ago(seconds: float) -> str:
    """The time some seconds ago, in the form of now_iso()."""
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def loads(value: Any, default: Any) -> Any:
    """Decode a JSON column, tolerating NULL/garbage and already-decoded values."""
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        out = json.loads(value)
    except (TypeError, ValueError):
        return default
    if default is not None and not isinstance(out, type(default)):
        return default
    return out


def dumps(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def provider(row: dict) -> dict:
    # Header values are write-only like api_key: custom headers are where Azure-style
    # ("api-key"), gateway and proxy credentials live. Names are returned with "" values.
    headers = loads(row.get("headers"), {})
    header_names = [str(k) for k in headers]
    return {
        "id": row["id"],
        "name": row.get("name") or "",
        "protocol": row.get("protocol") or "openai",
        "base_url": row.get("base_url") or "",
        "model": row.get("model") or "",
        "has_key": bool(row.get("api_key")),
        "headers": {name: "" for name in header_names},
        "header_keys": header_names,
        "verify_tls": bool(row.get("verify_tls", 1)),
        "vision": bool(row.get("vision")),
        "context_tokens": int(row.get("context_tokens") or 64000),
        "max_output_tokens": int(row.get("max_output_tokens") or 8192),
        "temperature": row.get("temperature"),
        "extra_body": loads(row.get("extra_body"), {}),
        "is_default": bool(row.get("is_default")),
    }


DELIVERIES = ("program", "server")       # who gets the secrets of a resource


def local_network(row: dict) -> list[str]:
    """The program's "Local network access" entries (stored by ProgramService, already validated)."""
    value = loads(row.get("local_network"), [])
    return [str(e) for e in value if isinstance(e, str)] if isinstance(value, list) else []


def approval_mode(row: dict) -> str:
    """The choice of the user, from the two columns it is stored in."""
    return OUTSIDE if row.get("outside_cards") else row.get("approval_mode") or "auto"


def program_template(row: dict | None) -> dict | None:
    """Program.template, from a row of ``team_template_programs``."""
    return None if row is None else {"id": row["template"], "role": row["role"], "variant": row["variant"],
                                     "team_id": row["team_id"], "lead": bool(row["lead"])}


def program_static(row: dict) -> dict:
    """The stored part of a Program. ProgramService adds status/desktop/control/last_message."""
    return {
        "id": row["id"],
        "slug": row["slug"],
        "name": row.get("name") or "",
        "role": row.get("role") or "",
        "color": row.get("color") or "cyan",
        "provider_id": row.get("provider_id"),
        "model": row.get("model") or None,
        "approval_mode": approval_mode(row),
        "allowed_tools": loads(row.get("allowed_tools"), []),
        "allow_sudo": bool(row.get("allow_sudo")),
        "allow_internet": bool(row.get("allow_internet")),
        "local_network": local_network(row),
        "host_gpu_tools": bool(row.get("host_gpu_tools")),
        "max_steps": int(row.get("max_steps") or 80),
        "display": row.get("display"),
        "position": row.get("position"),
        "avatar_version": row.get("avatar_version") or None,
        "paused": bool(row.get("paused")),
        "last_activity_at": row.get("last_activity_at"),
        "created_at": row.get("created_at"),
    }


def message(row: dict) -> dict:
    kind = row.get("kind") or "text"
    stored = dict(loads(row.get("tool"), {}))
    # Which other programs are behind a tool call or a question (team_messages.py). It is kept with the
    # tool card; a question has no card, so there is nothing else in it.
    origin = stored.pop("origin", None)
    tool = None
    if kind == "tool_call" or stored:
        tool = stored
        if isinstance(tool, dict) and tool:
            if "image" in row:
                tool["has_image"] = row["image"] is not None
            elif "has_image" in row:
                tool["has_image"] = bool(row["has_image"])
            else:
                tool["has_image"] = bool(tool.get("has_image"))
            tool.setdefault("args", {})
            tool.setdefault("status", "running")
            tool.setdefault("result", "")
        else:
            tool = None
    return {
        "id": row["id"],
        "program_id": row.get("program_id"),
        "run_id": row.get("run_id"),
        "role": row.get("role") or "assistant",
        "kind": kind,
        "content": row.get("content") or "",
        "reasoning": row.get("reasoning") or "",
        "tool": tool,
        "origin": origin,
        # Pictures the user attached (SPEC 4.2); the callers fill it with attach_images().
        "images": list(row.get("images") or []),
        "source": row.get("source") or "user",
        "streaming": bool(row.get("streaming", False)),
        "created_at": row.get("created_at"),
    }


def message_image(row: dict) -> dict:
    """One attached picture, without its bytes (GET .../messages/{mid}/images/{iid} serves them)."""
    return {
        "id": row["id"],
        "mime": row.get("mime") or "",
        "name": row.get("name") or "",
        "size": int(row.get("size") or 0),
        "width": row.get("width"),
        "height": row.get("height"),
        "saved_path": row.get("path") or None,
        **({"removed": True} if row.get("removed") else {}),        # by a clean-up (Settings > Storage)
    }


def attach_images(db: Any, rows: list[dict]) -> list[dict]:
    """Set ``row["images"]`` on the message rows that have attached pictures (one query for
    all of them; rows selected with MESSAGE_COLUMNS say whether they have any)."""
    ids = [row["id"] for row in rows if row.get("image_count")]
    if not ids:
        return rows
    found: dict[int, list[dict]] = {}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        for image in db.q("SELECT %s FROM message_images WHERE message_id IN (%s) ORDER BY message_id, position, id"
                          % (MESSAGE_IMAGE_COLUMNS, ",".join("?" * len(chunk))), chunk):
            found.setdefault(image["message_id"], []).append(message_image(image))
    for row in rows:
        if row["id"] in found:
            row["images"] = found[row["id"]]
    return rows


def attach_origins(db: Any, rows: list[dict]) -> list[dict]:
    """Set ``row["origin"]``, ``row["to"]``, ``row["gpu"]`` and ``row["can_always"]`` on approvals: they are kept with
    the message that shows the call."""
    for row in rows:
        found = db.one("SELECT tool FROM messages WHERE id=?", (row.get("message_id"),))
        tool = loads(found["tool"], {}) if found else {}
        row["origin"], row["to"] = tool.get("origin"), tool.get("to")
        row["gpu"], row["rule"], row["can_always"] = tool.get("gpu"), tool.get("rule"), tool.get("can_always")
    return rows


def approval(row: dict) -> dict:
    """``row``: from ``approvals``, after ``attach_origins``."""
    args = loads(row.get("args"), {})
    # A card of the coding agent says which session and model ask, and why (code_agent.py).
    code = args.pop("_code", None) if str(row.get("tool") or "").startswith("code_") else None
    rule = row.get("rule") or (code.pop("rule", None) if isinstance(code, dict) else None)
    return {
        "id": row["id"],
        "program_id": row.get("program_id"),
        "message_id": row.get("message_id"),
        "tool": row.get("tool") or "",
        "args": args,
        "status": row.get("status") or "pending",
        "origin": row.get("origin"),
        "to": row.get("to"),
        "gpu": row.get("gpu"),
        "can_always": row.get("can_always") is not False,       # can the user choose "always allow" for this call?
        "created_at": row.get("created_at"),
        **({"code": code} if code is not None else {}),
        # {"text"}: only there when a rule, and not the program's approval mode, wants the question.
        **({"rule": rule} if rule else {}),
    }


def mcp_state_of(row: dict, program_id: int | None = None) -> tuple[dict, int | None]:
    """The connection state (cached tools, server info, last error) of an mcp resource as it
    applies to ``program_id``, and the program that state belongs to.

    An HTTP server is contacted from the control server, so there is one state per resource
    (second value None). A command (stdio) server runs one instance per program, as that program's
    user: what one program's instance answers must never decide what another program is offered, so
    its state is kept per program: ``{"programs": {"<program id>": state}}``. For a shared stdio resource
    and no ``program_id`` (the Settings list) the most recently updated instance is shown."""
    cfg = loads(row.get("mcp"), {})
    raw = loads(row.get("mcp_state"), {})
    if not isinstance(raw, dict):
        raw = {}
    if cfg.get("transport") != "stdio":
        return raw, None
    per = raw.get("programs") if isinstance(raw.get("programs"), dict) else {}
    owner = row.get("program_id") or program_id
    if owner:
        state = per.get(str(owner))
        return (dict(state) if isinstance(state, dict) else {}), int(owner)
    best: tuple[float, str, dict] | None = None
    for key, state in per.items():
        if not isinstance(state, dict) or not str(key).isdigit():
            continue
        stamp = state.get("updated_ts")
        stamp = float(stamp) if isinstance(stamp, (int, float)) else 0.0
        if best is None or stamp > best[0]:
            best = (stamp, str(key), state)
    if best is None:
        return {}, None
    return dict(best[2]), int(best[1])


def mcp_public(row: dict, info: dict | None = None, program_id: int | None = None) -> dict:
    """The ``mcp`` part of a Resource: configuration without secret values (header and env
    values are write-only: names are returned with "" values) plus the read-only state of the
    last connection (for a command server: of ``program_id``'s instance, see ``mcp_state_of``).
    ``info`` = ``{"slug", "names": {tool: function name}}`` from McpManager."""
    cfg = loads(row.get("mcp"), {})
    state, state_program = mcp_state_of(row, program_id)
    transport = cfg.get("transport") if cfg.get("transport") in MCP_TRANSPORTS else "http"
    disabled = [str(n) for n in cfg.get("disabled_tools") or [] if isinstance(n, str)]
    names = (info or {}).get("names") or {}
    changed = state.get("changed") if isinstance(state.get("changed"), dict) else {}
    pins = state.get("pins") if isinstance(state.get("pins"), dict) else {}
    tools = []
    for tool in state.get("tools") if isinstance(state.get("tools"), list) else []:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
            continue
        entry = {"name": tool["name"], "description": str(tool.get("description") or ""),
                 "enabled": tool["name"] not in disabled, "exposed_as": names.get(tool["name"])}
        if tool.get("note"):
            entry["note"] = str(tool["note"])
        if tool["name"] in changed:
            # Its definition differs from the accepted one, or it is a tool not seen before: not
            # offered until accepted (mcp.py). The client sends ``digest`` back to accept exactly
            # this definition, so it is shown in full: description and input schema.
            entry["changed"] = True
            entry["new"] = tool["name"] not in pins
            entry["digest"] = str(changed[tool["name"]])
            if isinstance(tool.get("input_schema"), dict):
                entry["input_schema"] = tool["input_schema"]
        tools.append(entry)
    error = str(state.get("last_error") or "")
    out: dict = {
        "transport": transport,
        "enabled": cfg.get("enabled") is not False,
        "timeout_seconds": int(cfg.get("timeout_seconds") or 60),
        "disabled_tools": disabled,
        # -- read-only state -----------------------------------------------------------------
        "status": "error" if error else ("ok" if state.get("fetched_at") else "untested"),
        "last_error": error,
        "fetched_at": state.get("fetched_at") or None,
        "server": state.get("server") if isinstance(state.get("server"), dict) and state.get("server") else None,
        "tools": tools,
        "tool_count": len(tools),
        "changed_tools": sorted(t["name"] for t in tools if t.get("changed")),
        "dropped_tools": int(state.get("dropped") or 0),
        "slug": (info or {}).get("slug"),
    }
    if transport == "http":
        headers = cfg.get("headers") if isinstance(cfg.get("headers"), dict) else {}
        out.update({"url": str(cfg.get("url") or ""), "headers": {str(k): "" for k in headers},
                    "header_keys": [str(k) for k in headers], "verify_tls": cfg.get("verify_tls") is not False})
    else:
        env = cfg.get("env") if isinstance(cfg.get("env"), dict) else {}
        out.update({"command": str(cfg.get("command") or ""),
                    "args": [str(a) for a in cfg.get("args") or []],
                    "env": {str(k): "" for k in env}, "env_keys": [str(k) for k in env],
                    "cwd": str(cfg.get("cwd") or ""),
                    # the program whose instance the state above describes (None: never run)
                    "state_program_id": state_program if state else None})
    return out


def resource(row: dict, mcp_info: dict | None = None, program_id: int | None = None) -> dict:
    env = loads(row.get("env"), {})
    out = {
        "id": row["id"],
        "name": row.get("name") or "",
        "kind": row.get("kind") or "note",
        "location": row.get("location") or "",
        "notes": row.get("notes") or "",
        "env": {k: "" for k in env},  # values are write-only
        "env_keys": list(env.keys()),
        "scope": "program" if row.get("program_id") else "shared",
        "delivery": row.get("delivery") or "program",        # "server": the program never gets the values
    }
    if out["kind"] == "mcp":
        out["mcp"] = mcp_public(row, mcp_info, program_id)
    return out


def routine(row: dict) -> dict:
    return {
        "id": row["id"],
        "program_id": row.get("program_id"),
        "name": row.get("name") or "",
        "schedule": row.get("schedule") or "",
        "prompt": row.get("prompt") or "",
        "enabled": bool(row.get("enabled")),
        "last_run_at": row.get("last_run_at"),
        "next_run_at": row.get("next_run_at"),
        "last_status": row.get("last_status"),
    }


def audit_entry(row: dict) -> dict:
    return {
        "id": row["id"],
        "at": row.get("at"),
        "actor": row.get("actor") or "system",
        "action": row.get("action") or "",
        "detail": row.get("detail") or "",
    }
