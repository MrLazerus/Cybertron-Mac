"""Grid preferences and speech to text (SPEC 4.3): ``GET/PUT /api/settings`` and
``POST /api/transcribe``.

Speech to text is for the chat prompt. The browser engine runs in the browser (the grid is not
involved); the provider engine posts a recording here, and it is forwarded to the chosen
OpenAI-compatible provider's ``/audio/transcriptions`` with that provider's key, which never
reaches the browser. The audio is held in memory for that one request only: it is not written to
disk, and neither the audio nor the text is logged or audited.
"""

from __future__ import annotations

import re

from aiohttp import web

from . import llm
from .api_util import ApiError, as_str, get_ctx, json_response, read_json

ENGINES = ("browser", "provider")
DEFAULT_MODEL = "whisper-1"
MAX_AUDIO_BYTES = 25 * 1024 * 1024          # the usual transcription API limit
# settings table keys
KEY_ENGINE = "speech_engine"
KEY_PROVIDER = "speech_provider_id"
KEY_MODEL = "speech_model"
KEY_LANGUAGE = "speech_language"
_LANGUAGE_RE = re.compile(r"^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{1,8}){0,3}$")
# The transcription endpoint takes ISO-639-1 (two letters); only the first part is sent.
_PROVIDER_LANGUAGE_RE = re.compile(r"^[A-Za-z]{2}(?:-|$)")
_CHOOSE = "Choose one in Settings > Speech to text."


def speech_settings(db) -> dict:
    """The stored speech-to-text choice, with defaults. Never fails on odd stored values."""
    engine = db.get_setting(KEY_ENGINE) or "browser"
    try:
        provider_id = int(db.get_setting(KEY_PROVIDER) or "")
    except ValueError:
        provider_id = None
    return {
        "engine": engine if engine in ENGINES else "browser",
        "provider_id": provider_id,
        "model": db.get_setting(KEY_MODEL) or DEFAULT_MODEL,
        "language": db.get_setting(KEY_LANGUAGE) or "",
    }


def grid_settings(db) -> dict:
    return {"speech": speech_settings(db)}


def _provider_row(db, provider_id: int) -> dict | None:
    return db.one("SELECT * FROM providers WHERE id=?", (provider_id,))


def _validate_speech(db, data) -> dict:
    if not isinstance(data, dict):
        raise ApiError(400, "speech must be an object")
    out = speech_settings(db)
    if "engine" in data:
        if data["engine"] not in ENGINES:
            raise ApiError(400, 'speech.engine must be "browser" or "provider"')
        out["engine"] = data["engine"]
    if "provider_id" in data:
        value = data["provider_id"]
        if value is None:
            out["provider_id"] = None
        elif isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ApiError(400, "speech.provider_id must be a provider id or null")
        else:
            out["provider_id"] = value
    if "model" in data:
        model = as_str(data, "model", max_len=200)
        if any(ord(c) < 32 for c in model):
            raise ApiError(400, "model contains an invalid character")
        out["model"] = model or DEFAULT_MODEL
    if "language" in data:
        language = as_str(data, "language", max_len=35)
        if language and not _LANGUAGE_RE.match(language):
            raise ApiError(400, "language must be empty (automatic) or a language tag such as en or en-US")
        out["language"] = language
    if out["engine"] == "provider":
        if out["provider_id"] is None:
            raise ApiError(400, "Pick the provider that transcribes")
        row = _provider_row(db, out["provider_id"])
        if row is None:
            raise ApiError(400, "No such provider")
        if (row.get("protocol") or "openai") != "openai":
            raise ApiError(400, "Claude-protocol providers have no speech-to-text API: pick an OpenAI-compatible provider")
        if out["language"] and not _PROVIDER_LANGUAGE_RE.match(out["language"]):
            raise ApiError(400, "The provider engine needs a two-letter language (en, de, en-US) or empty (automatic)")
    elif "provider_id" in data and out["provider_id"] is not None:
        row = _provider_row(db, out["provider_id"])
        if row is None:
            raise ApiError(400, "No such provider")
        if (row.get("protocol") or "openai") != "openai":
            raise ApiError(400, "Claude-protocol providers have no speech-to-text API: pick an OpenAI-compatible provider")
    return out


async def get_settings(request: web.Request) -> web.Response:
    return json_response(grid_settings(get_ctx(request).db))


async def put_settings(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    data = await read_json(request)
    unknown = sorted(set(data) - {"speech"})
    if unknown:
        raise ApiError(400, f"Unknown setting: {unknown[0]}")
    if "speech" in data:
        speech = _validate_speech(ctx.db, data["speech"])
        with ctx.db.tx():
            ctx.db.set_setting(KEY_ENGINE, speech["engine"])
            ctx.db.set_setting(KEY_PROVIDER, None if speech["provider_id"] is None else str(speech["provider_id"]))
            ctx.db.set_setting(KEY_MODEL, speech["model"])
            ctx.db.set_setting(KEY_LANGUAGE, speech["language"] or None)
        ctx.audit.log("user", "settings.update", {"speech": {"engine": speech["engine"], "provider_id": speech["provider_id"]}})
    settings = grid_settings(ctx.db)
    ctx.events.publish("settings.updated", settings)
    return json_response(settings)


async def _read_audio(request: web.Request) -> bytes:
    """The raw body, at most MAX_AUDIO_BYTES (read here: the app-wide body limit is smaller)."""
    if request.content_length is not None and request.content_length > MAX_AUDIO_BYTES:
        raise ApiError(413, "The recording is too large (at most 25 MB)")
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await request.content.read(256 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_AUDIO_BYTES:
            raise ApiError(413, "The recording is too large (at most 25 MB)")
        chunks.append(chunk)
    return b"".join(chunks)


async def post_transcribe(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    speech = speech_settings(ctx.db)
    if speech["engine"] != "provider":
        raise ApiError(409, "Speech to text uses the browser on this grid; nothing is transcribed here")
    if speech["provider_id"] is None:
        raise ApiError(409, "No provider is chosen for speech to text. " + _CHOOSE)
    row = _provider_row(ctx.db, speech["provider_id"])
    if row is None:
        raise ApiError(409, "The provider chosen for speech to text no longer exists. " + _CHOOSE)
    if (row.get("protocol") or "openai") != "openai":
        raise ApiError(409, "Claude-protocol providers have no speech-to-text API. " + _CHOOSE)
    mime = request.content_type.lower()
    if mime not in llm.AUDIO_EXTENSIONS:
        raise ApiError(415, "Send the recording as audio (webm, ogg, mp4, mpeg, wav or flac)")
    audio = await _read_audio(request)
    if not audio:
        raise ApiError(400, "No audio was received")
    try:
        text = await llm.transcribe(row, audio, mime, speech["model"], speech["language"])
    except llm.TranscriptionError as exc:
        raise ApiError(exc.reply_status, str(exc))
    except llm.LLMError as exc:             # its key is locked
        raise ApiError(503, str(exc))
    return json_response({"text": text})


def setup_routes(app: web.Application) -> None:
    r = app.router
    r.add_get("/api/settings", get_settings)
    r.add_put("/api/settings", put_settings)
    r.add_post("/api/transcribe", post_transcribe)
