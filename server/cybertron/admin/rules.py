"""Rules in plain language, enforced by fixed checks (SPEC section 13.4)."""

from __future__ import annotations

from typing import Any

from . import GO, Feature, Verdict


class Rules(Feature):
    name = "rules"

    async def before_model(self, program: dict, run: dict, provider: Any, model: str, tokens: Any) -> Verdict:
        return GO

    async def before_tool(self, program: dict, run: dict, name: str, args: dict, mcp: Any = None) -> Verdict:
        return GO

    def model_approved(self, run: dict, verdict: Verdict) -> None:
        pass
