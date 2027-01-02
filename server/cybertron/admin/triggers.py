"""Work that starts when something happens (SPEC section 13.6)."""

from __future__ import annotations

from typing import Any

from . import GO, Feature, Verdict


class Triggers(Feature):
    name = "triggers"

    def before_tool(self, program: dict, run: dict, name: str, args: dict, mcp: Any = None) -> Verdict:
        return GO
