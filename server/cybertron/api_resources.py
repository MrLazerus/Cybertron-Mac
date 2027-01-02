"""Resources (per program and shared, incl. MCP servers) and routines (SPEC 4.3)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from aiohttp import web

from . import audience
from . import mcp as mcp_mod
from . import serialize, teams, vault
from .api_util import (
    ApiError, as_bool, as_int, as_str, get_ctx, json_response, path_int, read_json, require_program, runtime_call,
)
from .gridctl import GridctlError

log = logging.getLogger("cybertron.api")

ENV_KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
# Variables the desktop/programd units rely on; a resource must not shadow them.
RESERVED_ENV = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "DISPLAY", "PYTHONPATH", "PYTHONHOME", "LD_PRELOAD",
    "LD_LIBRARY_PATH", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "CDP_PORT",
    "DISPLAY_NUM", "GEOMETRY", "INTERNET", "IFS", "BASH_ENV", "ENV",
})
MAX_RESOURCES = 100
MAX_STDIO_SERVERS = 8               # programd runs at most this many MCP servers per program
MAX_MCP_HEADERS = 20
MAX_MCP_ARGS = 64
HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}$")
# Headers the MCP client sets itself (or that would break the exchange).
FORBIDDEN_HEADERS = frozenset({
    "host", "content-length", "content-type", "accept", "accept-encoding", "transfer-encoding", "connection",
    "mcp-session-id", "mcp-protocol-version", "last-event-id", "te", "upgrade", "expect",
})
MAX_ROUTINES = 100
_SIMPLE_SCHEDULE_RE = re.compile(r"^(every\s+\d{1,5}\s*[mhd]|[0-9*,/\-]+(\s+[0-9*,/\-a-zA-Z]+){4})$")


# =============================================================================================
# resources (per program: program_id = the program; shared: program_id = 0, with the programs of its audience)
# =============================================================================================
_KEEP = object()        # an item of a shared PUT without "audience": keep the stored one


def _resource_rows(ctx, program_id: int) -> list[dict]:
    return ctx.db.q("SELECT * FROM resources WHERE program_id=? ORDER BY id", (program_id,))


def shared_rows_for(ctx, program_id: int) -> list[dict]:
    """The shared resources whose audience includes ``program_id`` (audience.py): the only shared
    rows whose variables, listing or tools may reach that program."""
    return audience.filter_resources(ctx.db, _resource_rows(ctx, 0), program_id)


def _clean_env(raw, previous: dict) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or len(raw) > 50:
        raise ApiError(400, "env must be an object of variable names to values")
    out: dict[str, str] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not ENV_KEY_RE.match(key):
            raise ApiError(400, f"Invalid variable name {key!r}: use A-Z, 0-9 and _ (not starting with a digit)")
        if key in RESERVED_ENV or key.startswith("CYBERTRON_"):
            raise ApiError(400, f"{key} is reserved and cannot be set by a resource")
        if value is None:
            value = ""
        if not isinstance(value, str) or len(value) > 8000:
            raise ApiError(400, f"Invalid value for {key}")
        if any(c in value for c in "\r\n\x00"):
            raise ApiError(400, f"The value of {key} must be a single line")
        if value == "":
            if key in previous:           # "" = keep the stored secret
                out[key] = previous[key]
            continue                      # a new variable without a value is dropped
        if vault.unreadable(value):       # looks like one of our encrypted values
            raise ApiError(400, f"Invalid value for {key}")
        out[key] = value
    return out


def _merged(resources: list[dict]) -> dict[str, str]:
    """Later resources win on duplicate names."""
    merged: dict[str, str] = {}
    for res in resources:
        if res.get("delivery") == "server":
            continue                    # only through this server (secret_requests.py)
        # What cannot be decrypted now is left out; the file is written again when it can.
        merged.update({k: v for k, v in res["env"].items() if not vault.unreadable(v)})
    return merged


def env_file_text(resources: list[dict]) -> str:
    """Merged KEY=value lines for gridctl program-env."""
    return "".join(f"{k}={v}\n" for k, v in _merged(resources).items())


def program_variables(ctx, program_id: int) -> dict[str, str]:
    """What is in the env file of a program."""
    return _merged([*_env_of(shared_rows_for(ctx, program_id)), *_env_of(_resource_rows(ctx, program_id))])


def _env_of(rows: list[dict]) -> list[dict]:
    return [{"env": serialize.loads(r.get("env"), {}), "delivery": r.get("delivery")} for r in rows]


def program_env_text(ctx, program_id: int, own: list[dict] | None = None, shared: list[dict] | None = None) -> str:
    """What belongs in a program's env file: the variables of every shared resource shared with
    the program, then the program's own (a program's own value wins when both set the same name)."""
    shared = _env_of(shared_rows_for(ctx, program_id)) if shared is None else shared
    own = _env_of(_resource_rows(ctx, program_id)) if own is None else own
    return env_file_text([*shared, *own])


def _env_dirty(ctx) -> set:
    dirty = getattr(ctx, "env_dirty", None)
    if dirty is None:
        dirty = ctx.env_dirty = set()
    return dirty


@dataclass
class _EnvFile:
    """What is known about the env file of a program for as long as somebody changes it. All of them share it: what
    one does counts for the others."""
    text: str | None            # what is in it; None: nobody can say
    failed: bool                # ... because the last write has failed
    users: int = 0              # how many changes are going on


class EnvChange:
    """``with EnvChange(ctx, program_ids) as change``: what these programs find in their env files changes, on the
    VM and in the database. Both can happen only one after the other, so for as long as it takes nobody can say
    what such a program can get at, and no message is delivered to it or from it. It is marked in
    ``ctx.env_dirty`` from the start: also when the server ends in the middle, the file is written again.
    When the last of several changes at the same time ends, the mark goes if the file agrees with the database."""

    def __init__(self, ctx, program_ids: list[int]) -> None:
        self.ctx, self.ids = ctx, list(program_ids)

    def _shown(self) -> dict[int, str]:
        """What the pages say about these programs."""
        return {p: what for p, what in self.ctx.programs.unclear_access().items() if p in self.ids}

    def __enter__(self) -> "EnvChange":
        ctx, writing = self.ctx, _env_writing(self.ctx)
        self.shown = self._shown()
        owed = _env_dirty(ctx) & set(self.ids)          # an earlier write has failed: written even if nothing changes
        # With locked secrets the file can hold variables that the text does not show, and one of them may be going.
        blind = ctx.db.vault.state == "locked"
        known = {p: _EnvFile(None if p in owed or blind else program_env_text(ctx, p), p in owed)
                 for p in self.ids if p not in writing}
        with ctx.db.tx():
            for program_id in self.ids:
                _env_dirty(ctx).add(program_id)
        writing.update(known)                           # from here on nothing can fail: ``__exit__`` has to follow
        for program_id in self.ids:
            writing[program_id].users += 1
        return self

    def differs(self, program_id: int, text: str | None = None) -> bool:
        """Is something else in the file than this, or than what the database says?"""
        return _env_writing(self.ctx)[program_id].text != (program_env_text(self.ctx, program_id) if text is None else text)

    async def write(self, program: dict, text: str | None = None) -> None:
        """Raises GridctlError. After a timeout the file can have been written all the same."""
        entry, text = _env_writing(self.ctx)[program["id"]], program_env_text(self.ctx, program["id"]) if text is None else text
        whose, entry.text, failed = self._whose(program["id"]), None, True
        try:
            await self.ctx.gridctl.run("program-env", program["slug"], stdin=text)
            failed = False
        finally:
            if self._whose(program["id"]) == whose:     # otherwise the id belongs to another program by now
                entry.text, entry.failed = None if failed else text, failed

    def _whose(self, program_id: int) -> dict | None:
        return self.ctx.db.one("SELECT slug, created_at FROM programs WHERE id=?", (program_id,))

    def __exit__(self, *exc: object) -> None:
        ctx, writing, last = self.ctx, _env_writing(self.ctx), []
        for program_id in self.ids:
            writing[program_id].users -= 1
            if not writing[program_id].users:
                last.append((program_id, writing.pop(program_id).text))
        try:
            with ctx.db.tx():
                if ctx.db.vault.state == "locked":      # without the values: written again when they can be read (Keeper)
                    ctx.db.set_setting(vault.BEHIND, "1")
                for program_id, text in last:
                    if self._whose(program_id) is None or text == program_env_text(ctx, program_id):
                        _env_dirty(ctx).discard(program_id)
        finally:
            if self._shown() != self.shown:
                teams.refresh(ctx)
            messages = getattr(ctx, "team_messages", None)
            if messages is not None:
                messages.poke()                         # what has waited for the end of this


def _env_writing(ctx) -> dict[int, _EnvFile]:
    if getattr(ctx, "env_writing", None) is None:
        ctx.env_writing = {}
    return ctx.env_writing


@contextlib.asynccontextmanager
async def _env_turn(ctx, program_id: int):
    """One after the other for each program: what is written last has to be what the database says in the end."""
    if getattr(ctx, "env_turns", None) is None:
        ctx.env_turns = {}
    async with ctx.env_turns.setdefault(program_id, asyncio.Lock()):
        yield


async def sync_program_env(ctx, program: dict) -> None:
    """Write the program's env file from the database (new program, or retry after a failed write).
    Raises GridctlError."""
    async with _env_turn(ctx, program["id"]):
        with EnvChange(ctx, [program["id"]]) as change:
            await change.write(program)


async def retry_dirty_env(ctx) -> int:
    """Start-up: rewrite the env file of every program still marked dirty (the mark is kept in the
    database, ``settings.env_dirty``, so a write that failed before a restart, for example one
    removing a revoked shared secret, is not forgotten). Returns how many are still dirty."""
    dirty = _env_dirty(ctx)
    for program_id in sorted(dirty):
        program = ctx.db.one("SELECT id, slug FROM programs WHERE id=?", (program_id,))
        if program is None:
            dirty.discard(program_id)
            continue
        try:
            await sync_program_env(ctx, program)
        except GridctlError as exc:
            log.warning("env file of %s still not written: %s", program["slug"], exc)
            ctx.audit.log("system", "resources.env_failed", {"slug": program["slug"], "error": str(exc)})
    return len(dirty)


# -- MCP server configuration (resource kind "mcp") --------------------------------------------
def _mcp_headers(raw, previous: dict, keep_previous: bool) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or len(raw) > MAX_MCP_HEADERS:
        raise ApiError(400, f"mcp.headers must be an object of at most {MAX_MCP_HEADERS} header names to values")
    stored = {str(k).lower(): (k, v) for k, v in previous.items()}
    out: dict[str, str] = {}
    seen: set[str] = set()
    for name, value in raw.items():
        if not isinstance(name, str) or not HEADER_NAME_RE.match(name):
            raise ApiError(400, f"Invalid header name {name!r}")
        low = name.lower()
        if low in FORBIDDEN_HEADERS:
            raise ApiError(400, f"The header {name} is set by Cybertron and cannot be configured")
        if low in seen:
            raise ApiError(400, f"The header {name} is listed twice")
        seen.add(low)
        if value is None:
            value = ""
        if not isinstance(value, str) or len(value) > 8000:
            raise ApiError(400, f"Invalid value for header {name}")
        if any(c in value for c in "\r\n\x00"):
            raise ApiError(400, f"The value of header {name} must be a single line")
        if vault.unreadable(value):
            raise ApiError(400, f"Invalid value for header {name}")
        if value == "":
            if low in stored and keep_previous:   # "" = keep the stored secret
                out[name] = stored[low][1]
                continue
            if low in stored:
                raise ApiError(400, f"Enter the value of header {name} again: the server address changed, and "
                                    "stored header values are never sent to a different address")
            raise ApiError(400, f"Header {name} needs a value")
        out[name] = value
    return out


def _mcp_url(raw) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ApiError(400, "mcp.url is required for an HTTP MCP server")
    url = raw.strip()
    if len(url) > 2000 or any(c.isspace() or ord(c) < 32 for c in url):
        raise ApiError(400, "mcp.url is not a valid URL")
    try:
        parts = urlsplit(url)
        parts.port                  # noqa: B018 - raises ValueError for a bad port
    except ValueError:
        raise ApiError(400, "mcp.url is not a valid URL")
    if parts.scheme.lower() not in ("http", "https"):
        raise ApiError(400, "mcp.url must start with http:// or https://")
    if not parts.hostname:
        raise ApiError(400, "mcp.url needs a host name")
    if parts.username is not None or parts.password is not None:
        raise ApiError(400, "mcp.url must not contain a user name or password; put credentials in headers")
    if parts.fragment:
        raise ApiError(400, "mcp.url must not contain a #fragment")
    return url


def _clean_mcp(raw, previous: dict | None) -> dict:
    """Validate the ``mcp`` object of a resource. ``previous`` is the stored configuration of
    the same resource (secrets given as "" are taken from it)."""
    if not isinstance(raw, dict):
        raise ApiError(400, "An MCP server needs an mcp object (transport, url or command, …)")
    previous = previous or {}
    transport = raw.get("transport")
    if transport not in serialize.MCP_TRANSPORTS:
        raise ApiError(400, "mcp.transport must be one of: " + ", ".join(serialize.MCP_TRANSPORTS))
    disabled = raw.get("disabled_tools") or []
    if (not isinstance(disabled, list) or len(disabled) > 1000
            or any(not isinstance(n, str) or not n or len(n) > 128 for n in disabled)):
        raise ApiError(400, "mcp.disabled_tools must be a list of tool names")
    cfg: dict = {
        "transport": transport,
        "enabled": as_bool(raw, "enabled", True),
        "timeout_seconds": as_int(raw, "timeout_seconds", mcp_mod.DEFAULT_TIMEOUT_S, mcp_mod.MIN_TIMEOUT_S,
                                  mcp_mod.MAX_TIMEOUT_S),
        "disabled_tools": list(dict.fromkeys(disabled)),
    }
    same_transport = previous.get("transport") == transport
    if transport == "http":
        cfg["url"] = _mcp_url(raw.get("url"))
        # Stored header values are only reused while they keep going to the same origin.
        same_origin = (same_transport and bool(previous.get("url"))
                       and mcp_mod.origin_of(str(previous.get("url"))) == mcp_mod.origin_of(cfg["url"]))
        cfg["headers"] = _mcp_headers(raw.get("headers"), previous.get("headers") or {} if same_transport else {},
                                      same_origin)
        cfg["verify_tls"] = as_bool(raw, "verify_tls", True)
        return cfg
    command = as_str(raw, "command", max_len=500, required=True)
    if "\n" in command or "\r" in command:
        raise ApiError(400, "mcp.command must be a single line")
    args = raw.get("args") or []
    if (not isinstance(args, list) or len(args) > MAX_MCP_ARGS
            or any(not isinstance(a, str) or len(a) > 4000 or "\x00" in a for a in args)):
        raise ApiError(400, f"mcp.args must be a list of at most {MAX_MCP_ARGS} strings (one argument each; "
                            "no shell is involved)")
    cwd = as_str(raw, "cwd", max_len=1000)
    if cwd and (cwd.startswith("/") or ".." in cwd.replace("\\", "/").split("/") or "\n" in cwd):
        raise ApiError(400, "mcp.cwd must be a folder inside the program's home, written relative to it "
                            "(for example projects/tools or ~/projects/tools)")
    try:
        env = _clean_env(raw.get("env"), previous.get("env") or {} if same_transport else {})
    except ApiError as exc:
        raise ApiError(exc.status, "mcp.env: " + exc.message)
    cfg.update({"command": command, "args": list(args), "env": env, "cwd": cwd})
    return cfg


def _mcp_audit(cfg: dict) -> dict:
    out = {"transport": cfg.get("transport"), "enabled": cfg.get("enabled") is not False,
           "disabled_tools": len(cfg.get("disabled_tools") or [])}
    if cfg.get("transport") == "http":
        scheme, host, port = mcp_mod.origin_of(str(cfg.get("url") or ""))
        out.update({"origin": f"{scheme}://{host}:{port}", "header_keys": list(cfg.get("headers") or {}),
                    "verify_tls": cfg.get("verify_tls") is not False})
    else:
        out.update({"command": cfg.get("command"), "args": len(cfg.get("args") or []),
                    "env_keys": list(cfg.get("env") or {})})
    return out


def _stdio_count(rows_or_items: list[dict]) -> int:
    count = 0
    for item in rows_or_items:
        if item.get("kind") != "mcp":
            continue
        cfg = item["mcp"] if isinstance(item.get("mcp"), dict) else serialize.loads(item.get("mcp"), {})
        if cfg.get("transport") == "stdio" and cfg.get("enabled") is not False:
            count += 1
    return count


def _resources_reply(ctx, program_id: int, **extra) -> dict:
    """``{"resources": [own]}`` and, for a program, ``"shared": [the shared ones, read-only here]``."""
    manager = getattr(ctx, "mcp", None)
    info = manager.describe(program_id) if manager is not None else {}
    # A command (stdio) MCP server's state is per program: a program sees that of its own instance.
    rules = audience.restricted(ctx.db, audience.RESOURCE)

    def one(row: dict) -> dict:
        obj = serialize.resource(row, info.get(row["id"]), program_id)
        if not row.get("program_id"):
            ids = rules.get(str(row["id"]))
            obj["audience"] = None if ids is None else sorted(ids)
        return obj

    out = {"resources": [one(r) for r in _resource_rows(ctx, program_id)]}
    if program_id:
        # Only the shared resources shared with this program (audience.py).
        out["shared"] = [one(r) for r in shared_rows_for(ctx, program_id)]
    out.update(extra)
    return out


def _delivery(item: dict, old: dict | None, name: str, kind: str, location: str) -> tuple[str | None, dict]:
    """(who gets the secrets, the stored ones that "" stands for). ``"server"``: they are never given to the program,
    only put into requests to the address of the resource (secret_requests.py). Without the key it stays as it is.
    Secrets that were kept from the program are not handed over, nor sent to another address, by a change of the
    resource alone: they have to be entered again, like the headers of an MCP server."""
    from .secret_requests import origin         # late: it needs this module

    stored = (old or {}).get("delivery") or "program"
    value = item.get("delivery")
    value = ("program" if kind == "mcp" else stored) if value is None else value
    if value not in serialize.DELIVERIES:
        raise ApiError(400, "delivery must be one of: " + ", ".join(serialize.DELIVERIES))
    if value == "server" and (kind == "mcp" or origin(location) is None):
        raise ApiError(400, f"{name}: secrets can be kept from the program only for a resource whose location is a web "
                            "address (http:// or https://, without a user name or password in it)")
    previous = serialize.loads(old["env"], {}) if old else {}
    if old and stored == "server" and (value != "server" or origin(location) != origin(old["location"] or "")):
        env = item.get("env")
        again = [k for k, v in env.items() if k in previous and v in ("", None)] if isinstance(env, dict) else []
        if again:
            raise ApiError(400, f"{name}: enter the value of {', '.join(again)} again. " + (
                "The address changed, and a secret that is kept from the program is never sent to a different address."
                if value == "server" else "A secret that was kept from the program is not handed over to it."))
    return (value if value == "server" else None), previous


def _parse_items(items, old_rows: list[dict], ctx=None) -> list[dict]:
    """``ctx`` is given for the shared list only: then an item's ``audience`` (null = every
    program, or program ids) is read too; without the key the stored audience is kept. A program's
    own resources have no audience (the key is ignored there)."""
    if not isinstance(items, list) or len(items) > MAX_RESOURCES:
        raise ApiError(400, "resources must be a list")
    by_id = {r["id"]: r for r in old_rows}
    by_name = {r["name"]: r for r in old_rows}
    new: list[dict] = []
    used_ids: set[int] = set()
    for item in items:
        if not isinstance(item, dict):
            raise ApiError(400, "each resource must be an object")
        name = as_str(item, "name", max_len=100, required=True)
        kind = item.get("kind") or "note"
        if kind not in serialize.RESOURCE_KINDS:
            raise ApiError(400, "kind must be one of: " + ", ".join(serialize.RESOURCE_KINDS))
        rid = item.get("id")
        old = None
        if isinstance(rid, int) and not isinstance(rid, bool) and rid in by_id and rid not in used_ids:
            old = by_id[rid]
        elif name in by_name and by_name[name]["id"] not in used_ids:
            old = by_name[name]
        if old is not None:
            used_ids.add(old["id"])
        location = as_str(item, "location", max_len=2000)
        delivery, previous = _delivery(item, old, name, kind, location)
        res = {
            "id": old["id"] if old else None,
            "name": name,
            "kind": kind,
            "location": location,
            "delivery": delivery,
            "notes": as_str(item, "notes", max_len=8000),
            "env": _clean_env(item.get("env"), previous),
            "mcp": None,
            "mcp_state": None,
            "audience": _KEEP,
        }
        if ctx is not None and "audience" in item:
            try:
                res["audience"] = audience.clean(ctx.db, item.get("audience"))
            except audience.AudienceError as exc:
                raise ApiError(400, f"{name}: {exc}")
        if kind == "mcp":
            old_cfg = serialize.loads(old.get("mcp"), {}) if old and old.get("kind") == "mcp" else {}
            try:
                res["mcp"] = _clean_mcp(item.get("mcp"), old_cfg)
            except ApiError as exc:
                raise ApiError(exc.status, f"{name}: {exc.message}")
            # The cached tool list stays only while the server is reached the same way; the
            # pinned definitions stay in any case (a new address or token is no reason to trust
            # what the server says next, nor to keep ALWAYS ALLOW for definitions never seen).
            if old_cfg and mcp_mod.fingerprint(old_cfg) == mcp_mod.fingerprint(res["mcp"]):
                res["mcp_state"] = old.get("mcp_state")
            elif old_cfg:
                res["mcp_state"] = mcp_mod.carry_pins(old.get("mcp_state"), old_cfg, res["mcp"])
        new.append(res)
    return new


def _slug_owners(ctx, program_ids: list[int]) -> dict[int, dict[str, int]]:
    manager = getattr(ctx, "mcp", None)
    if manager is None:
        return {}
    return {program_id: manager.slug_owners(program_id) for program_id in program_ids}


def _prune_mcp_grants(ctx, before: dict[int, dict[str, int]]) -> list[int]:
    """ALWAYS ALLOW for an MCP tool is stored as its function name ``mcp__<slug>__<tool>``,
    and the slug comes from the resource name. After a change to the resources a grant is kept
    only while its slug still stands for the same resource (id): a server that was added,
    renamed or deleted must never inherit the approval given to another one.
    Called in the transaction of that change, so that neither is ever stored without the other.
    Returns the programs to publish once it is committed."""
    from . import secret_requests               # late: it needs this module

    after = _slug_owners(ctx, list(before))
    changed = []
    for program_id, owners in before.items():
        program = ctx.db.one("SELECT id, slug, allowed_tools FROM programs WHERE id=?", (program_id,))
        if program is None:
            continue
        allowed = serialize.loads(program.get("allowed_tools"), [])
        if not isinstance(allowed, list):
            continue
        kept, removed = [], []
        requests = secret_requests.grants(ctx, program_id)
        for name in allowed:
            if secret_requests.is_grant(name) and name not in requests:
                removed.append(name)
                continue
            if mcp_mod.is_mcp_tool(name):
                slug = name[len(mcp_mod.TOOL_PREFIX):].split("__", 1)[0]
                owner = owners.get(slug)
                if owner is None or after.get(program_id, {}).get(slug) != owner:
                    removed.append(name)
                    continue
            kept.append(name)
        if not removed:
            continue
        ctx.db.x("UPDATE programs SET allowed_tools=? WHERE id=?", (serialize.dumps(kept), program_id))
        ctx.audit.log("system", "approval.grants_removed", {"slug": program["slug"], "tools": removed,
                                                             "reason": "MCP resources changed" if any(map(mcp_mod.is_mcp_tool, removed))
                                                             else "resources changed"})
        changed.append(program_id)
    return changed


def _publish_programs(ctx, program_ids: list[int]) -> None:
    programs = getattr(ctx, "programs", None)
    for program_id in program_ids if programs is not None else ():
        try:
            programs.publish(program_id)
        except Exception:
            log.exception("publishing program %s failed", program_id)


def _seal_items(ctx, new: list[dict]) -> list[dict]:
    """Encrypt what is going to be stored (vault.py). Called before anything is changed: without a key a new
    secret is refused."""
    try:
        for res in new:
            if "stored" not in res:
                res["stored"] = (ctx.db.vault.seal_env(res["env"]),
                                 ctx.db.vault.seal_mcp(res["mcp"]) if res["mcp"] is not None else None)
    except vault.SecretsLocked as exc:
        raise ApiError(exc.status, str(exc), code=exc.code)
    return new


def _store(ctx, program_id: int, old_rows: list[dict], new: list[dict]) -> None:
    _seal_items(ctx, new)
    affected = [program_id] if program_id else [b["id"] for b in ctx.db.q("SELECT id FROM programs ORDER BY position, id")]
    grants_before = _slug_owners(ctx, affected)
    with ctx.db.tx():
        # The connection state may have been written since the caller read ``old_rows`` (a
        # discovery finishing while the env file was being written): keep what is stored now.
        current = {r["id"]: r for r in ctx.db.q("SELECT id, kind, mcp, mcp_state FROM resources WHERE program_id=?",
                                                (program_id,))}
        for res in new:
            now = current.get(res["id"]) if res["id"] is not None else None
            if res["kind"] == "mcp" and now is not None and now.get("kind") == "mcp":
                now_cfg = serialize.loads(now.get("mcp"), {})
                same = mcp_mod.fingerprint(now_cfg) == mcp_mod.fingerprint(res["mcp"])
                res["mcp_state"] = (now.get("mcp_state") if same
                                    else mcp_mod.carry_pins(now.get("mcp_state"), now_cfg, res["mcp"]))
        ctx.db.x("DELETE FROM resources WHERE program_id=?", (program_id,))
        if not program_id:
            # A removed shared resource takes its audience with it (its id may be reused).
            kept_ids = {res["id"] for res in new if res["id"] is not None}
            for row in old_rows:
                if row["id"] not in kept_ids:
                    audience.forget(ctx.db, audience.RESOURCE, row["id"])
        for res in new:
            rid = ctx.db.x(
                "INSERT INTO resources(id, program_id, name, kind, location, notes, env, mcp, mcp_state, delivery) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (res["id"], program_id, res["name"], res["kind"], res["location"], res["notes"],
                 *res["stored"], res["mcp_state"], res["delivery"]),
            )
            if not program_id and res.get("audience", _KEEP) is not _KEEP:
                audience.put(ctx.db, audience.RESOURCE, rid, res["audience"])
        lost_grants = _prune_mcp_grants(ctx, grants_before)
    manager = getattr(ctx, "mcp", None)
    if manager is not None:
        # Sessions (and stdio processes) of servers that were removed, switched off or are now
        # reached differently end here; the next use starts afresh.
        kept = {res["id"]: res for res in new if res["id"] is not None and res["kind"] == "mcp"}
        for row in old_rows:
            if row.get("kind") != "mcp":
                continue
            res = kept.get(row["id"])
            if (res is None or res["mcp"].get("enabled") is False
                    or mcp_mod.fingerprint(res["mcp"]) != mcp_mod.fingerprint(serialize.loads(row.get("mcp"), {}))):
                manager.forget_resource(row["id"])
        if not program_id:
            manager.revoke_unshared()
    _publish_programs(ctx, lost_grants)
    ctx.events.publish("resources.updated", {"program_id": program_id or None})
    teams.refresh(ctx)          # the HTTP MCP servers of a program are part of what it can reach


def _audit_list(new: list[dict]) -> list[dict]:
    out = []
    for res in new:
        entry = {"name": res["name"], "kind": res["kind"], "env_keys": list(res["env"])}
        if res["delivery"]:
            entry["delivery"] = res["delivery"]
        if res.get("audience", _KEEP) is not _KEEP:
            entry["audience"] = res["audience"]
        if res["mcp"] is not None:
            entry["mcp"] = _mcp_audit(res["mcp"])
        out.append(entry)
    return out


async def get_resources(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    row = require_program(request)
    return json_response(_resources_reply(ctx, row["id"]))


async def put_resources(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    program = require_program(request)
    data = await read_json(request)
    ctx.programs.require_same(program)      # a request can arrive slowly
    async with _env_turn(ctx, program["id"]):
        ctx.programs.require_same(program)
        old_rows = _resource_rows(ctx, program["id"])
        new = _seal_items(ctx, _parse_items(data.get("resources"), old_rows))
        shared_rows = shared_rows_for(ctx, program["id"])
        if _stdio_count(new) + _stdio_count(shared_rows) > MAX_STDIO_SERVERS:
            raise ApiError(400, f"A program can run at most {MAX_STDIO_SERVERS} command (stdio) MCP servers, shared "
                                "ones included; switch one off first")
        env_text = env_file_text([*_env_of(shared_rows), *new])
        with EnvChange(ctx, [program["id"]]) as change:
            if change.differs(program["id"], env_text):
                try:
                    await change.write(program, env_text)
                except GridctlError as exc:         # after a timeout it can have been written all the same
                    ctx.programs.require_same(program)
                    raise ApiError(exc.status, f"Could not update the program's environment: {exc}")
                # Deleted meanwhile, or it could not be created? The next program may have its id.
                ctx.programs.require_same(program)
            # A shared resource can have changed during the write. Whoever did that waits for its turn here.
            _store(ctx, program["id"], old_rows, new)
    ctx.audit.log("user", "resources.update", {"slug": program["slug"], "resources": _audit_list(new)})
    return json_response(_resources_reply(ctx, program["id"]))


async def get_shared_resources(request: web.Request) -> web.Response:
    return json_response(_resources_reply(get_ctx(request), 0))


def _audience_of(ctx, res: dict, old_rules: dict) -> list[int] | None:
    """The audience an item of a shared PUT ends up with (``_KEEP``: the stored one; a new
    resource without one: every program)."""
    if res.get("audience", _KEEP) is not _KEEP:
        return res["audience"]
    if res["id"] is None:
        return None
    ids = old_rules.get(str(res["id"]))
    return None if ids is None else sorted(ids)


def _check_stdio_limit(ctx, programs: list[dict], items: list[dict], audiences: list) -> None:
    """Every program may run at most MAX_STDIO_SERVERS command servers: its own plus the shared
    ones shared with it. ``audiences[i]`` is the audience of ``items[i]``."""
    for program in programs:
        mine = [item for item, ids in zip(items, audiences) if ids is None or program["id"] in ids]
        if _stdio_count(mine) + _stdio_count(_resource_rows(ctx, program["id"])) > MAX_STDIO_SERVERS:
            raise ApiError(400, f"A program can run at most {MAX_STDIO_SERVERS} command (stdio) MCP servers, "
                                f"shared ones included; {program['name']} would exceed that")


async def _push_env(ctx, programs: list[dict], change: EnvChange) -> list[str]:
    """Write the env file of every program whose text has changed (or whose last write failed). Returns
    warnings for the programs whose file could not be written."""
    warnings: list[str] = []
    for program in programs:
        async with _env_turn(ctx, program["id"]):
            row = ctx.db.one("SELECT slug FROM programs WHERE id=?", (program["id"],))
            if row is None or row["slug"] != program["slug"] or not change.differs(program["id"]):
                continue
            try:
                await change.write(program)
            except GridctlError as exc:
                warnings.append(f"Could not update the environment of {program['name']}: {exc}")
                ctx.audit.log("system", "resources.env_failed", {"slug": program["slug"], "error": str(exc)})
    return warnings


async def put_shared_resources(request: web.Request) -> web.Response:
    """Replace the shared resources. Their variables go into the env file of every program they are
    shared with (a program's own resource wins on a name clash); a program whose file could not be
    written is reported in ``warnings`` and tried again with the next resource change."""
    ctx = get_ctx(request)
    data = await read_json(request)
    old_rows = _resource_rows(ctx, 0)
    new = _seal_items(ctx, _parse_items(data.get("resources"), old_rows, ctx))
    programs = ctx.db.q("SELECT id, slug, name FROM programs ORDER BY position, id")
    old_rules = audience.restricted(ctx.db, audience.RESOURCE)
    _check_stdio_limit(ctx, programs, new, [_audience_of(ctx, res, old_rules) for res in new])
    with EnvChange(ctx, [program["id"] for program in programs]) as change:
        _store(ctx, 0, old_rows, new)
        ctx.audit.log("user", "resources.shared_update", {"resources": _audit_list(new)})
        warnings = await _push_env(ctx, programs, change)
    return json_response(_resources_reply(ctx, 0, **({"warnings": warnings} if warnings else {})))


async def put_shared_audience(request: web.Request) -> web.Response:
    """``PUT /api/resources/shared/{rid}/audience {"audience": null | [program ids]}``: who one
    shared resource is shared with. Applied at once everywhere: env files are rewritten, the
    MCP sessions of programs that lost it end, their ALWAYS ALLOW grants for it are dropped."""
    ctx = get_ctx(request)
    rid = path_int(request, "rid")
    data = await read_json(request)
    # Looked up after the body is read, and nothing below awaits until the audience is stored:
    # a shared PUT running during the body read may have deleted this resource, and a new one
    # may have been given its id; the rule must apply to the resource that exists now.
    row = ctx.db.one("SELECT * FROM resources WHERE id=? AND program_id=0", (rid,))
    if row is None:
        raise ApiError(404, "No such shared resource")
    if "audience" not in data:
        raise ApiError(400, "audience is required: null (every program) or a list of program ids")
    try:
        ids = audience.clean(ctx.db, data.get("audience"))
    except audience.AudienceError as exc:
        raise ApiError(400, str(exc))
    programs = ctx.db.q("SELECT id, slug, name FROM programs ORDER BY position, id")
    others = [r for r in _resource_rows(ctx, 0) if r["id"] != rid]
    old_rules = audience.restricted(ctx.db, audience.RESOURCE)
    _check_stdio_limit(ctx, programs, [row, *others],
                       [ids, *(None if str(r["id"]) not in old_rules else old_rules[str(r["id"])] for r in others)])
    previous = audience.get(ctx.db, audience.RESOURCE, rid)
    grants_before = _slug_owners(ctx, [program["id"] for program in programs])
    with EnvChange(ctx, [program["id"] for program in programs]) as change:
        with ctx.db.tx():
            audience.put(ctx.db, audience.RESOURCE, rid, ids)
            lost_grants = _prune_mcp_grants(ctx, grants_before)
        manager = getattr(ctx, "mcp", None)
        if manager is not None:
            was = {program["id"] for program in programs} if previous is None else set(previous)
            now = {program["id"] for program in programs} if ids is None else set(ids)
            manager.revoke_unshared(rid, was - now)
        _publish_programs(ctx, lost_grants)
        ctx.events.publish("resources.updated", {"program_id": None})    # also reloads every program's tab
        teams.refresh(ctx)
        ctx.audit.log("user", "resources.shared_audience", {"id": rid, "name": row.get("name"),
                                                            "from": previous, "to": ids})
        warnings = await _push_env(ctx, programs, change)
    return json_response(_resources_reply(ctx, 0, **({"warnings": warnings} if warnings else {})))


# -- MCP: test connection -------------------------------------------------------------------------
async def _mcp_test(ctx, row: dict | None, program: dict | None) -> web.Response:
    from .api_core import kill_on

    if row is None:
        raise ApiError(404, "No such resource")
    if row.get("kind") != "mcp":
        raise ApiError(400, "This resource is not an MCP server")
    manager = getattr(ctx, "mcp", None)
    if manager is None:
        raise ApiError(501, "MCP support is not available")
    if kill_on(ctx):
        raise ApiError(409, "The kill switch is on. Turn it off to test MCP servers.")
    cfg = mcp_mod.load_config(row)
    if cfg.get("transport") == "stdio" and program is None:
        raise ApiError(400, "A command (stdio) MCP server runs as a program's user: pass ?program=<id> to choose "
                            "the program to test it with")
    result = await manager.test(row, program)
    fresh = ctx.db.one("SELECT * FROM resources WHERE id=?", (row["id"],)) or row
    info = manager.describe(program["id"] if program else 0).get(row["id"])
    resource = serialize.resource(fresh, info, program["id"] if program else None)
    ctx.audit.log("user", "mcp.test", {"resource": row.get("name"), "id": row["id"], "ok": result["ok"],
                                        "slug": program["slug"] if program else None})
    return json_response({"ok": result["ok"], "server": result["server"], "tools": resource["mcp"]["tools"],
                          "error": result["error"], "resource": resource})


async def test_program_mcp(request: web.Request) -> web.Response:
    """A program's own MCP server, or a shared one, tried as that program."""
    ctx = get_ctx(request)
    program = require_program(request)
    row = ctx.db.one("SELECT * FROM resources WHERE id=? AND program_id IN (?, 0)", (path_int(request, "rid"), program["id"]))
    if row is not None and not row.get("program_id") and not audience.allows(ctx.db, audience.RESOURCE, row["id"], program["id"]):
        row = None                      # a shared resource not shared with this program: none of its business
    return await _mcp_test(ctx, row, program)


async def test_shared_mcp(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    row = ctx.db.one("SELECT * FROM resources WHERE id=? AND program_id=0", (path_int(request, "rid"),))
    program = None
    raw = request.query.get("program")
    if raw not in (None, ""):
        if not raw.isdigit():
            raise ApiError(400, "program must be a program id")
        program = ctx.db.one("SELECT * FROM programs WHERE id=?", (int(raw),))
        if program is None:
            raise ApiError(404, "No such program")
        if row is not None and not audience.allows(ctx.db, audience.RESOURCE, row["id"], program["id"]):
            # Testing as a program connects as that program (a command server runs as its
            # user, with the server's secrets): only for programs the resource is shared with.
            raise ApiError(403, f"This shared resource is not shared with {program['name']}")
    return await _mcp_test(ctx, row, program)


# -- MCP: accept changed tool definitions ---------------------------------------------------------
async def _mcp_accept(request: web.Request, ctx, row: dict | None, program: dict | None) -> web.Response:
    """Body ``{"digests": {tool name: digest}}``: the pending definitions the user was shown
    (``digest`` of each changed tool in the resource). They become the accepted ones; for a
    command server only ``program``'s instance (None: every instance whose pending definition is the
    one shown). 409 when a definition changed again since it was shown."""
    if row is None:
        raise ApiError(404, "No such resource")
    if row.get("kind") != "mcp":
        raise ApiError(400, "This resource is not an MCP server")
    manager = getattr(ctx, "mcp", None)
    if manager is None:
        raise ApiError(501, "MCP support is not available")
    data = await read_json(request, allow_empty=True)
    digests = data.get("digests") if isinstance(data, dict) else None
    if not isinstance(digests, dict) or len(digests) > mcp_mod.MAX_TOOLS_PER_SERVER \
            or not all(isinstance(k, str) and isinstance(v, str) and len(v) <= 128 for k, v in digests.items()):
        raise ApiError(400, "digests must map tool names to the digest of the definition shown")
    accepted, stale = manager.accept_changes(row, program["id"] if program else None, digests)
    if stale:
        raise ApiError(409, "The definition of %s changed again since this page was loaded. Read the new "
                            "definition, then accept it." % ", ".join(stale[:8]))
    if accepted:
        ctx.audit.log("user", "mcp.tool_accepted", {"resource": row.get("name"), "id": row["id"], "tools": accepted,
                                                     "digests": {n: digests[n] for n in accepted},
                                                     "slug": program["slug"] if program else None})
    fresh = ctx.db.one("SELECT * FROM resources WHERE id=?", (row["id"],)) or row
    info = manager.describe(program["id"] if program else 0).get(row["id"])
    return json_response({"ok": True, "accepted": accepted,
                          "resource": serialize.resource(fresh, info, program["id"] if program else None)})


async def accept_program_mcp(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    program = require_program(request)
    row = ctx.db.one("SELECT * FROM resources WHERE id=? AND program_id IN (?, 0)", (path_int(request, "rid"), program["id"]))
    if row is not None and not row.get("program_id") and not audience.allows(ctx.db, audience.RESOURCE, row["id"], program["id"]):
        row = None
    return await _mcp_accept(request, ctx, row, program)


async def accept_shared_mcp(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    row = ctx.db.one("SELECT * FROM resources WHERE id=? AND program_id=0", (path_int(request, "rid"),))
    return await _mcp_accept(request, ctx, row, None)


# =============================================================================================
# routines
# =============================================================================================
def _check_schedule(text: str) -> str:
    """Normalised schedule text, validated by the runtime's scheduler when it is available."""
    text = " ".join(text.split())
    try:
        from . import scheduler  # owned by the runtime half
    except Exception:
        scheduler = None
    validate = getattr(scheduler, "validate_schedule", None) if scheduler else None
    if callable(validate):
        try:
            return str(validate(text) or text)
        except Exception as exc:
            raise ApiError(400, f"Invalid schedule: {exc}")
    if not _SIMPLE_SCHEDULE_RE.match(text):
        raise ApiError(400, "Invalid schedule: use 5-field cron (e.g. '0 9 * * 1-5') or 'every 30m'")
    return text


def _next_run(schedule: str) -> str | None:
    try:
        from . import scheduler
        fn = getattr(scheduler, "next_run_iso", None)
        return fn(schedule) if callable(fn) else None
    except Exception:
        return None


def _poke_scheduler(ctx) -> None:
    """Let the scheduler re-plan now instead of at its next poll."""
    for owner in (getattr(ctx.runtime, "scheduler", None), ctx.runtime):
        poke = getattr(owner, "poke", None)
        if callable(poke):
            try:
                poke()
            except Exception:
                log.exception("scheduler poke failed")
            return


def _routine(ctx, routine_id: int) -> dict:
    row = ctx.db.one("SELECT * FROM routines WHERE id=?", (routine_id,))
    if row is None:
        raise ApiError(404, "No such routine")
    return row


def _routine_reply(row: dict, status: int = 200) -> web.Response:
    obj = serialize.routine(row)
    return json_response({"routine": obj, **obj}, status=status)


async def list_routines(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    program = require_program(request)
    rows = ctx.db.q("SELECT * FROM routines WHERE program_id=? ORDER BY id", (program["id"],))
    return json_response({"routines": [serialize.routine(r) for r in rows]})


async def create_routine(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    program = require_program(request)
    data = await read_json(request)
    name = as_str(data, "name", max_len=100, required=True)
    schedule = _check_schedule(as_str(data, "schedule", max_len=100, required=True))
    prompt = as_str(data, "prompt", max_len=20000, required=True)
    enabled = as_bool(data, "enabled", True)
    if ctx.db.one("SELECT COUNT(*) AS n FROM routines WHERE program_id=?", (program["id"],))["n"] >= MAX_ROUTINES:
        raise ApiError(409, "Too many routines for this program")
    routine_id = ctx.db.x(
        "INSERT INTO routines(program_id, name, schedule, prompt, enabled, last_run_at, next_run_at, last_status) "
        "VALUES(?,?,?,?,?,NULL,?,NULL)",
        (program["id"], name, schedule, prompt, 1 if enabled else 0, _next_run(schedule) if enabled else None),
    )
    ctx.audit.log("user", "routine.create", {"slug": program["slug"], "id": routine_id, "name": name, "schedule": schedule})
    _poke_scheduler(ctx)
    return _routine_reply(_routine(ctx, routine_id), 201)


async def update_routine(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    routine_id = path_int(request, "id")
    row = _routine(ctx, routine_id)
    data = await read_json(request)
    changes: dict[str, object] = {}
    if "name" in data:
        changes["name"] = as_str(data, "name", max_len=100, required=True)
    if "schedule" in data:
        changes["schedule"] = _check_schedule(as_str(data, "schedule", max_len=100, required=True))
    if "prompt" in data:
        changes["prompt"] = as_str(data, "prompt", max_len=20000, required=True)
    if "enabled" in data:
        changes["enabled"] = 1 if as_bool(data, "enabled") else 0
    changes = {k: v for k, v in changes.items() if row.get(k) != v}
    if "schedule" in changes or "enabled" in changes:
        enabled = changes.get("enabled", row["enabled"])
        schedule = changes.get("schedule", row["schedule"])
        changes["next_run_at"] = _next_run(str(schedule)) if enabled else None
    if changes:
        sets = ", ".join(f"{k}=?" for k in changes)
        ctx.db.x(f"UPDATE routines SET {sets} WHERE id=?", (*changes.values(), routine_id))
        ctx.audit.log("user", "routine.update", {"id": routine_id, "fields": sorted(changes)})
        _poke_scheduler(ctx)
    return _routine_reply(_routine(ctx, routine_id))


async def delete_routine(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    routine_id = path_int(request, "id")
    row = _routine(ctx, routine_id)
    ctx.db.x("DELETE FROM routines WHERE id=?", (routine_id,))
    ctx.audit.log("user", "routine.delete", {"id": routine_id, "name": row["name"]})
    _poke_scheduler(ctx)
    return json_response({"ok": True})


async def run_routine(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    routine_id = path_int(request, "id")
    row = _routine(ctx, routine_id)
    from .api_core import kill_on

    if kill_on(ctx):
        raise ApiError(409, "The kill switch is on. Turn it off to run programs.")
    await runtime_call(ctx.runtime.run_routine(routine_id), "routine")
    ctx.audit.log("user", "routine.run", {"id": routine_id, "name": row["name"]})
    return json_response({"ok": True, "routine": serialize.routine(_routine(ctx, routine_id))})


def setup_routes(app: web.Application) -> None:
    r = app.router
    r.add_get(r"/api/programs/{id:\d+}/resources", get_resources)
    r.add_put(r"/api/programs/{id:\d+}/resources", put_resources)
    r.add_post(r"/api/programs/{id:\d+}/resources/{rid:\d+}/mcp/test", test_program_mcp)
    r.add_get("/api/resources/shared", get_shared_resources)
    r.add_put("/api/resources/shared", put_shared_resources)
    r.add_post(r"/api/resources/shared/{rid:\d+}/mcp/test", test_shared_mcp)
    r.add_post(r"/api/programs/{id:\d+}/resources/{rid:\d+}/mcp/accept", accept_program_mcp)
    r.add_post(r"/api/resources/shared/{rid:\d+}/mcp/accept", accept_shared_mcp)
    r.add_put(r"/api/resources/shared/{rid:\d+}/audience", put_shared_audience)
    r.add_get(r"/api/programs/{id:\d+}/routines", list_routines)
    r.add_post(r"/api/programs/{id:\d+}/routines", create_routine)
    r.add_put(r"/api/routines/{id:\d+}", update_routine)
    r.add_delete(r"/api/routines/{id:\d+}", delete_routine)
    r.add_post(r"/api/routines/{id:\d+}/run", run_routine)
