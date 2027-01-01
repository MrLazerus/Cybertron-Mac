"""Text that may be placed on a program's desktop clipboard (SPEC Deviations "Desktop paste").
The server and programd apply the same rules."""

from __future__ import annotations

MAX_TEXT_BYTES = 400_000        # as UTF-8


class ClipboardTextError(ValueError):
    """Why a text is refused; ``too_large`` tells 413 from 400."""

    def __init__(self, message: str, too_large: bool = False) -> None:
        super().__init__(message)
        self.too_large = too_large


def check_text_bytes(data: bytes) -> bytes:
    if not data:
        raise ClipboardTextError("The text is empty")
    if len(data) > MAX_TEXT_BYTES:
        raise ClipboardTextError("The text is too large: at most {:,} bytes can be pasted".format(MAX_TEXT_BYTES),
                                 too_large=True)
    if b"\x00" in data:
        raise ClipboardTextError("The text contains a NUL character")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        raise ClipboardTextError("The text is not valid UTF-8") from None
    return data


def encode_text(text: str) -> bytes:
    """``text`` as checked UTF-8. A lone surrogate (JSON can carry one) has no UTF-8 form."""
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        raise ClipboardTextError("The text is not valid Unicode") from None
    return check_text_bytes(data)
