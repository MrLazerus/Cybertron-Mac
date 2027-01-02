"""Snapshots of a program's files (SPEC section 13.3)."""

from __future__ import annotations

from typing import Any

from . import Feature


class Snapshots(Feature):
    name = "snapshots"

    async def before_execute(self, program: dict, run: dict, name: str, args: dict, mcp: Any = None) -> str:
        return ""
