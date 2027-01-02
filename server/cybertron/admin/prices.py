"""What a model call costs (SPEC section 13.1).

The prices are what the user has typed in, in US dollars per million tokens. Cybertron ships no list: it would be
wrong soon, and a cost rule that works with a wrong price is worse than one that asks.
"""

from __future__ import annotations

import json
from typing import Any

SETTING = "admin_prices"
MAX_PRICES = 200
MAX_PRICE = 10000.0


def read(db: Any) -> dict[str, dict]:
    """{"<provider id>:<model>": {"in": dollars, "out": dollars}}"""
    try:
        data = json.loads(db.get_setting(SETTING) or "{}")
    except ValueError:
        return {}
    return {key: value for key, value in data.items() if _valid(value)} if isinstance(data, dict) else {}


def _valid(value: Any) -> bool:
    return isinstance(value, dict) and all(
        isinstance(value.get(k), (int, float)) and not isinstance(value.get(k), bool) and 0 <= value[k] <= MAX_PRICE
        for k in ("in", "out"))


def write(db: Any, prices: dict[str, dict]) -> None:
    db.set_setting(SETTING, json.dumps({key: {"in": float(p["in"]), "out": float(p["out"])} for key, p in prices.items()}))


def key_of(provider_id: Any, model: str) -> str:
    return "%s:%s" % (provider_id, model)


def price_of(db: Any, provider_id: Any, model: str) -> dict | None:
    return read(db).get(key_of(provider_id, model))


def cost(db: Any, provider_id: Any, model: str, tokens_in: int, tokens_out: int) -> float | None:
    """Dollars, or None when nobody has said what this model costs."""
    price = price_of(db, provider_id, model)
    if price is None:
        return None
    return (max(0, tokens_in) * price["in"] + max(0, tokens_out) * price["out"]) / 1e6
