"""One question to a model outside of a program's conversation: for the extra check, suggestions and scorecards."""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any

from .. import vault
from ..llm import LLMClient, LLMResult, ProviderConfig


def provider_of(ctx: Any, program: dict | None = None) -> tuple[dict | None, str]:
    """(provider row, model) that a program uses; without a program, the default ones."""
    row = None
    if program is not None and program.get("provider_id"):
        row = ctx.db.one("SELECT * FROM providers WHERE id=?", (program["provider_id"],))
    row = row or ctx.db.one("SELECT * FROM providers ORDER BY is_default DESC, id LIMIT 1")
    model = str((program or {}).get("model") or "") or str((row or {}).get("model") or "")
    return row, model


def locked(row: dict | None) -> str:
    """Why a provider cannot be asked now, or "". Its key can be locked, for example right after a start. Work that starts by
    itself waits then, because it could only fail."""
    cfg = ProviderConfig.from_row(row) if row else None
    if cfg is None or not (vault.unreadable(cfg.api_key) or vault.any_unreadable(cfg.headers)):
        return ""
    return "Waits: the key of the AI provider is locked. Settings > Stored secrets says what to do."


def program_locked(ctx: Any, program_id: int) -> str:
    return locked(provider_of(ctx, ctx.db.one("SELECT * FROM programs WHERE id=?", (program_id,)))[0])


async def ask(row: dict, model: str, messages: list[dict], *, tools: list[dict] | None = None, max_tokens: int = 1000,
              timeout: float = 120, tries: int = 2) -> tuple[LLMResult, int]:
    """(result, milliseconds). Raises LLMError or asyncio.TimeoutError."""
    client = LLMClient(ProviderConfig.from_row(row), max_tries=tries)
    began = time.monotonic()
    result = await asyncio.wait_for(client.chat(messages, tools=tools, model=model, stream=False, max_tokens=max_tokens), timeout)
    return result, int((time.monotonic() - began) * 1000)


def json_in(text: str) -> Any:
    """The JSON object in an answer, also when a model has put words or a code fence around it. None when there is none."""
    text = re.sub(r"<think>.*?</think>", "", str(text or ""), flags=re.S)
    start = text.find("{")
    if start < 0:
        return None
    try:
        return json.JSONDecoder().raw_decode(text[start:])[0]
    except (ValueError, RecursionError):
        return None
