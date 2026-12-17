"""Tool result container, error type and text capping shared by every tool module."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field

TEXT_CAP = 16000
_HEAD = 10000
_TAIL = 5500


class ToolError(Exception):
    """Expected failure of a tool; the message is shown to the model as the tool result."""


def cap_text(text: str, cap: int = TEXT_CAP) -> str:
    """Keep the head and the tail of over-long text and mark the cut."""
    if len(text) <= cap:
        return text
    head = _HEAD if cap == TEXT_CAP else int(cap * 0.62)
    tail = _TAIL if cap == TEXT_CAP else max(0, cap - head - 120)
    cut = len(text) - head - tail
    return f"{text[:head]}\n\n[... {cut} characters cut ...]\n\n{text[-tail:] if tail else ''}"


@dataclass
class ToolResult:
    ok: bool = True
    text: str = ""
    images: list[dict] = field(default_factory=list)
    meta: dict = field(default_factory=dict)

    def add_image(self, data: bytes, mime: str = "image/png") -> None:
        self.images.append({"mime": mime, "b64": base64.b64encode(data).decode("ascii")})

    def to_wire(self) -> dict:
        return {
            "ok": bool(self.ok),
            "text": cap_text(self.text or ""),
            "images": self.images,
            "meta": self.meta,
        }


def fail(text: str, **meta) -> ToolResult:
    return ToolResult(ok=False, text=text, meta=meta)
