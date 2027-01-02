"""Role suggestions, which the user approves (SPEC section 13.10)."""

from __future__ import annotations

from typing import Any

from . import Feature


class Suggestions(Feature):
    name = "suggestions"
