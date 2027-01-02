"""Extra machines as workers (SPEC section 13.8)."""

from __future__ import annotations

from typing import Any

from . import GO, Feature, Verdict


class Machines(Feature):
    name = "machines"

    def before_tool(self, program: dict, run: dict, name: str, args: dict, mcp: Any = None) -> Verdict:
        return GO
