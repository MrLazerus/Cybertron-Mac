"""The flight recorder (SPEC section 13.1)."""

from __future__ import annotations

from typing import Any

from . import Feature


class Recorder(Feature):
    name = "recorder"

    def note(self, kind: str, **facts: Any) -> None:
        pass

    def audited(self, actor: str, action: str, detail: Any) -> None:
        pass
