"""LLM provider routes (SPEC 4.3). API keys and custom header values are write-only and never
serialized."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from aiohttp import web

from . import api_speech, serialize, teams, vault
from .api_util import (
    ApiError, as_bool, as_int, as_str, get_ctx, json_response, path_int, read_json, runtime_call,
)

_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,100}$")
_FIELDS = (
    "name", "base_url", "api_key", "model", "headers", "verify_tls", "vision", "context_tokens",
    "max_output_tokens", "temperature", "extra_body", "is_default", "protocol",
)
PROTOCOLS = ("openai", "anthropic")
ANTHROPIC_BASE_URL = "https://api.anthropic.com"


def _protocol(data: dict) -> str:
    if "protocol" not in data:
        return "openai"
    value = data["protocol"]
    if not isinstance(value, str) or value not in PROTOCOLS:
        raise ApiError(400, 'protocol must be "openai" or "anthropic"')
    return value


def _base_url(data: dict, protocol: str = "openai") -> str:
    if protocol == "anthropic" and data.get("base_url") in (None, ""):
        return ANTHROPIC_BASE_URL           # the one place this protocol usually lives
    url = as_str(data, "base_url", max_len=500, required=True).rstrip("/")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise ApiError(400, "base_url is not a valid URL")
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ApiError(400, "base_url must start with http:// or https://")
    if parts.username or parts.password:
        raise ApiError(400, "Put credentials in the API key field, not in the URL")
    return url


def _headers(value, stored: dict | None = None) -> dict:
    """Validated header map. Values are write-only (the API returns them as ""), so "" means
    "keep the stored value of this header" (names compare case-insensitively); a header left out
    is removed; a new header needs a value."""
    if value is None:
        return {}
    if not isinstance(value, dict) or len(value) > 30:
        raise ApiError(400, "headers must be an object of header names to values")
    kept = {str(k).lower(): v for k, v in (stored or {}).items() if isinstance(v, str)}
    out: dict[str, str] = {}
    seen: set[str] = set()
    for name, val in value.items():
        if not isinstance(name, str) or not _HEADER_NAME_RE.match(name):
            raise ApiError(400, f"Invalid header name: {name!r}")
        if not isinstance(val, str) or len(val) > 4000 or any(c in val for c in "\r\n\x00") or vault.unreadable(val):
            raise ApiError(400, f"Invalid value for header {name}")
        if name.lower() in seen:
            raise ApiError(400, f"Header {name} is listed twice")
        seen.add(name.lower())
        if val == "":
            if name.lower() not in kept:
                raise ApiError(400, f"Header {name} needs a value")
            val = kept[name.lower()]
        out[name] = val
    return out


def _extra_body(value) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ApiError(400, "extra_body must be a JSON object")
    if len(serialize.dumps(value)) > 20000:
        raise ApiError(400, "extra_body is too large")
    return value


def _temperature(value):
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 2:
        raise ApiError(400, "temperature must be a number between 0 and 2, or null")
    return float(value)


def _validate(data: dict, existing: dict | None) -> dict:
    """Column values for the keys present in ``data`` (all keys on create)."""
    create = existing is None
    out: dict[str, object] = {}
    if create or "name" in data:
        out["name"] = as_str(data, "name", max_len=80, required=True)
    if create or "protocol" in data:
        out["protocol"] = _protocol(data)
    protocol = str(out.get("protocol") or (existing or {}).get("protocol") or "openai")
    if create or "base_url" in data:
        out["base_url"] = _base_url(data, protocol)
    if create or "model" in data:
        out["model"] = as_str(data, "model", max_len=200, required=True)
    if "api_key" in data:
        key = data["api_key"]
        if key is None:
            out["api_key"] = ""
        elif (not isinstance(key, str) or len(key) > 8000 or any(c in key for c in "\r\n\x00")
              or vault.unreadable(key.strip())):        # looks like one of our encrypted values
            raise ApiError(400, "api_key is not valid")
        elif key.strip():
            out["api_key"] = key.strip()
        elif create:
            out["api_key"] = ""
    elif create:
        out["api_key"] = ""
    if create or "headers" in data:
        stored = serialize.loads(existing.get("headers"), {}) if existing else None
        out["headers"] = serialize.dumps(_headers(data.get("headers"), stored))
    if create or "verify_tls" in data:
        out["verify_tls"] = 1 if as_bool(data, "verify_tls", True) else 0
    if create or "vision" in data:
        out["vision"] = 1 if as_bool(data, "vision", False) else 0
    if create or "context_tokens" in data:
        out["context_tokens"] = as_int(data, "context_tokens", 64000, 1000, 20_000_000)
    if create or "max_output_tokens" in data:
        out["max_output_tokens"] = as_int(data, "max_output_tokens", 8192, 16, 2_000_000)
    if create or "temperature" in data:
        out["temperature"] = _temperature(data.get("temperature"))
    if create or "extra_body" in data:
        out["extra_body"] = serialize.dumps(_extra_body(data.get("extra_body")))
    if "is_default" in data:
        out["is_default"] = 1 if as_bool(data, "is_default") else 0
    return out


def _sealed(ctx, values: dict) -> dict:
    """As it is stored: secrets encrypted (vault.py)."""
    try:
        return ctx.db.vault.seal_provider(values)
    except vault.SecretsLocked as exc:
        raise ApiError(exc.status, str(exc), code=exc.code)


def _ensure_default(db, prefer: int | None = None) -> None:
    """Exactly one provider is the default (when any exist)."""
    if prefer is not None:
        db.x("UPDATE providers SET is_default = (id = ?)", (prefer,))
        return
    rows = db.q("SELECT id FROM providers WHERE is_default=1 ORDER BY id")
    if len(rows) == 1:
        return
    first = rows[0] if rows else db.one("SELECT id FROM providers ORDER BY id LIMIT 1")
    if first:
        db.x("UPDATE providers SET is_default = (id = ?)", (first["id"],))


def _row(ctx, provider_id: int) -> dict:
    row = ctx.db.one("SELECT * FROM providers WHERE id=?", (provider_id,))
    if row is None:
        raise ApiError(404, "No such provider")
    return row


def _reply(row: dict, status: int = 200) -> web.Response:
    obj = serialize.provider(row)
    return json_response({"provider": obj, **obj}, status=status)


async def list_providers(request: web.Request) -> web.Response:
    rows = get_ctx(request).db.q("SELECT * FROM providers ORDER BY id")
    return json_response({"providers": [serialize.provider(r) for r in rows]})


def _forget(ctx, provider_id: int) -> None:
    """What the runtime learnt about this provider (reasoning echo mode, token calibration,
    stream_options support) belongs to the old settings."""
    forget = getattr(ctx.runtime, "forget_provider", None)
    if forget is not None:
        try:
            forget(provider_id)
        except Exception:      # never fail a saved edit over a cache
            pass


async def create_provider(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    values = _sealed(ctx, _validate(await read_json(request), None))
    if ctx.db.one("SELECT COUNT(*) AS n FROM providers")["n"] >= 100:
        raise ApiError(409, "Too many providers")
    make_default = bool(values.pop("is_default", 0))
    with ctx.db.tx():
        cols = list(values)
        provider_id = ctx.db.x(
            f"INSERT INTO providers({', '.join(cols)}, is_default) VALUES({', '.join('?' for _ in cols)}, 0)",
            tuple(values[c] for c in cols),
        )
        _ensure_default(ctx.db, provider_id if make_default else None)
    ctx.audit.log("user", "provider.create", {"id": provider_id, "name": values["name"], "base_url": values["base_url"]})
    ctx.events.publish("providers.updated", {})
    teams.refresh(ctx)
    return _reply(_row(ctx, provider_id), 201)


async def update_provider(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    provider_id = path_int(request, "id")
    existing = _row(ctx, provider_id)
    values = _sealed(ctx, _validate(await read_json(request), existing))
    default_flag = values.pop("is_default", None)
    with ctx.db.tx():
        if values:
            assert all(k in _FIELDS for k in values)
            sets = ", ".join(f"{k}=?" for k in values)
            ctx.db.x(f"UPDATE providers SET {sets} WHERE id=?", (*values.values(), provider_id))
        if default_flag == 1:
            _ensure_default(ctx.db, provider_id)
        elif default_flag == 0 and existing["is_default"]:
            other = ctx.db.one("SELECT id FROM providers WHERE id != ? ORDER BY id LIMIT 1", (provider_id,))
            if other:  # the only provider stays the default
                _ensure_default(ctx.db, other["id"])
    fields = sorted(k for k in values if k != "api_key") + (["api_key"] if "api_key" in values else [])
    ctx.audit.log("user", "provider.update", {"id": provider_id, "fields": fields})
    _forget(ctx, provider_id)
    ctx.events.publish("providers.updated", {})
    teams.refresh(ctx)
    return _reply(_row(ctx, provider_id))


async def delete_provider(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    provider_id = path_int(request, "id")
    existing = _row(ctx, provider_id)
    with ctx.db.tx():
        affected = [r["id"] for r in ctx.db.q("SELECT id FROM programs WHERE provider_id=?", (provider_id,))]
        ctx.db.x("UPDATE programs SET provider_id=NULL WHERE provider_id=?", (provider_id,))
        ctx.db.x("DELETE FROM providers WHERE id=?", (provider_id,))
        _ensure_default(ctx.db)
        # Provider ids are reused (no AUTOINCREMENT): a later provider must not inherit the
        # speech-to-text choice, so it goes back to the browser engine.
        speech_cleared = ctx.db.get_setting(api_speech.KEY_PROVIDER) == str(provider_id)
        if speech_cleared:
            ctx.db.set_setting(api_speech.KEY_PROVIDER, None)
            ctx.db.set_setting(api_speech.KEY_ENGINE, "browser")
    ctx.audit.log("user", "provider.delete", {"id": provider_id, "name": existing["name"]})
    _forget(ctx, provider_id)
    ctx.events.publish("providers.updated", {})
    if speech_cleared:
        ctx.events.publish("settings.updated", api_speech.grid_settings(ctx.db))
    for program_id in affected:
        ctx.programs.publish(program_id)
    teams.refresh(ctx)          # programs on the default provider may have another one now too
    return json_response({"ok": True})


async def test_provider(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    row = _row(ctx, path_int(request, "id"))
    try:
        result = await runtime_call(ctx.runtime.test_provider(row), "provider test")
    except ApiError as exc:
        result = {"ok": False, "detail": exc.message, "latency_ms": 0, "tools_ok": False}
    if not isinstance(result, dict):
        result = {"ok": False, "detail": "No result", "latency_ms": 0, "tools_ok": False}
    out = {
        "ok": bool(result.get("ok")),
        "detail": ctx.guard.text(str(result.get("detail") or "")),
        "latency_ms": int(result.get("latency_ms") or 0),
        "tools_ok": bool(result.get("tools_ok")),
    }
    ctx.audit.log("user", "provider.test", {"id": row["id"], "ok": out["ok"]})
    return json_response(out)


async def provider_models(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    row = _row(ctx, path_int(request, "id"))
    try:
        models = await runtime_call(ctx.runtime.list_models(row), "model list")
    except ApiError:
        models = []
    if not isinstance(models, (list, tuple)):
        models = []
    return json_response({"models": [str(m) for m in models if m]})


def setup_routes(app: web.Application) -> None:
    r = app.router
    r.add_get("/api/providers", list_providers)
    r.add_post("/api/providers", create_provider)
    r.add_put(r"/api/providers/{id:\d+}", update_provider)
    r.add_delete(r"/api/providers/{id:\d+}", delete_provider)
    r.add_post(r"/api/providers/{id:\d+}/test", test_provider)
    r.add_get(r"/api/providers/{id:\d+}/models", provider_models)
