"""Hiding secret values before anything is recorded or sent on (SPEC section 13.1).

Three nets. The first two: every secret value that Cybertron itself keeps (keys of providers, secrets of resources and MCP
servers, and what the admin features store) is replaced wherever it turns up, also encoded; and text that has
the form of a well-known kind of key is replaced although nobody told us about it. The second net has holes by
nature: a password somebody typed into a chat looks like any other word. And the redactor of the stored secrets
(secret_guard.py), which also knows parts of them, such as the password in the address of a database.
"""

from __future__ import annotations

import base64
import json
import re
from typing import Any, Callable
from urllib.parse import quote

from .. import serialize, team_tools

HIDDEN = "[hidden]"
MIN_SECRET = 6
MAX_TEXT = 200_000              # characters of one text that are looked at; far more than is ever kept
EDGE = 5000

# Every repetition that can fail late has an upper limit: a program chooses these texts, and must not be able to stall
# the server with a long one.
# Forms of keys. Each keeps the word in front of the value, so that one still sees what was hidden.
_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S),
    re.compile(r"\b(?:sk|pk|rk)[-_][A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:gh[pousr]_|github_pat_|glpat-|xox[abposr]-|hf_|npm_|AIza|AKIA|ASIA)[A-Za-z0-9_-]{12,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,2000}\.[A-Za-z0-9_-]{8,8000}\.[A-Za-z0-9_-]*"),
)
_BEARER = re.compile(r"(?i)\b(bearer|basic)(\s+)[A-Za-z0-9._~+/=-]{8,}")
_URL_LOGIN = re.compile(r"(?i)\b([a-z][a-z0-9+.-]{0,30}://)[^\s/@:]*:[^\s/@]+@")
_NAMED = re.compile(r"""(?ix)
    ((?:(?:password|passwd|passphrase|secret|api[_-]?key|access[_-]?key|private[_-]?key|token|credential)[\w-]{0,60})
     ["']?\s*(?:=|:|\s=>\s)\s*)          # NAME=  "name": ...
    (?:"[^"\n]{3,}"|'[^'\n]{3,}'|[^\s"',;&|)}\]]{3,})""")
_OPTION = re.compile(r"(?i)(--?(?:password|passwd|secret|token|api-key|apikey)(?:\s+|=))(?:\"[^\"]*\"|'[^']*'|\S+)")
_SIGNED = re.compile(r"(?i)((?:[?&](?:amp;)?|\\u0026|%3F|%26)(?:sig|signature|x-(?:amz|goog)-signature)(?:=|%3D))"
                     r"[^&\s\"'<>#\\]{3,}")          # of a signed address, also inside JSON or another address
_SECRET_KEY = re.compile(r"(?i)password|passwd|passphrase|secret|api[_-]?key|access[_-]?key|private[_-]?key|"
                         r"^(?:auth(?:orization)?|cookie|token|[\w-]*[_-]token)$")


def _forms(secret: str) -> list[str]:
    """A secret as it stands in a text, and encoded. In base64 the letters depend on what stands around it, so only the part
    in the middle, which is always the same, can be looked for."""
    raw = secret.encode("utf-8", "replace")
    forms = [secret, quote(secret, safe=""), json.dumps(secret)[1:-1], raw.hex(), raw.hex().upper(), base64.b64encode(raw).decode()]
    for shift in range(3):
        middle = base64.b64encode(b"\0" * shift + raw).decode()[-(-shift * 8 // 6):(shift + len(raw)) * 8 // 6]
        if len(middle) >= 7:
            forms += [middle, middle.replace("+", "-").replace("/", "_")]
    return list(dict.fromkeys(forms))


class Redactor:
    def __init__(self, db: Any, more: Callable[[], list[str]] = list, guard: Callable[[], Any] = lambda: None):
        self.db = db
        self.more = more
        self.guard = guard          # -> secret_guard.Guard

    def known(self) -> team_tools.Secrets:
        """Read each time: a secret that was added a moment ago must be hidden too, and the tables are small."""
        found: dict[str, str] = {}

        def add(value: Any, name: str) -> None:
            text = str(value or "")
            for one in {text, *text.splitlines(), text.partition(" ")[2]}:      # "Bearer <token>"
                if len(one.strip()) >= MIN_SECRET:
                    for form in _forms(one.strip()):
                        found.setdefault(form, name)
        for row in self.db.q("SELECT api_key, headers FROM providers"):
            add(row["api_key"], "key")
            headers = serialize.loads(row["headers"], {})
            for name, value in headers.items() if isinstance(headers, dict) else ():
                add(value, str(name))
        for row in self.db.q("SELECT env, mcp FROM resources"):
            cfg = serialize.loads(row["mcp"], {})
            cfg = cfg if isinstance(cfg, dict) else {}
            for values in (serialize.loads(row["env"], {}), cfg.get("env"), cfg.get("headers")):
                for name, value in values.items() if isinstance(values, dict) else ():
                    add(value, str(name))
        for value in self.more():
            add(value, "admin")
        known = team_tools.Secrets(sorted(found.items(), key=lambda item: -len(item[0])))
        guard = self.guard()
        known.parts = guard.of(None) if guard is not None else None     # of nobody in particular: it says no names
        return known

    def text(self, text: str, known: team_tools.Secrets | None = None) -> str:
        if not text:
            return text
        if len(text) > MAX_TEXT:        # without the edge: a secret that the cut went through would not be recognized
            return self.text(text[:MAX_TEXT], known)[:-EDGE] + "… (%d characters in all)" % len(text)
        known = self.known() if known is None else known
        text = team_tools.mask_whole(text, known)
        if getattr(known, "parts", None):
            text = known.parts.text(text)
        for pattern in _PATTERNS:
            text = pattern.sub(HIDDEN, text)
        text = _BEARER.sub(r"\1\2" + HIDDEN, text)
        text = _URL_LOGIN.sub(r"\1" + HIDDEN + "@", text)
        text = _SIGNED.sub(r"\1" + HIDDEN, text)
        text = _OPTION.sub(r"\1" + HIDDEN, text)
        return _NAMED.sub(r"\1" + HIDDEN, text)

    def value(self, value: Any, known: team_tools.Secrets | None = None, depth: int = 0) -> Any:
        """The same for everything in a JSON value. What stands under a name like "password" goes as a whole."""
        known = self.known() if known is None else known
        if isinstance(value, str):
            return self.text(value, known)
        if depth > 12:
            return HIDDEN if isinstance(value, (dict, list, tuple)) else value
        if isinstance(value, dict):
            return {self.text(str(key), known): HIDDEN if _SECRET_KEY.search(str(key)) and isinstance(one, (str, dict, list)) and one
                    else self.value(one, known, depth + 1) for key, one in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.value(one, known, depth + 1) for one in value]
        return value


def clip(value: Any, limit: int) -> str:
    """JSON text of a value that is at most ``limit`` characters, and still JSON."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    if len(text) <= limit:
        return text

    def cut(one: Any, room: int) -> Any:
        if isinstance(one, str):
            return one if len(one) <= room else one[:room] + "… (%d characters left out)" % (len(one) - room)
        if isinstance(one, dict):
            return {str(key)[:80]: cut(item, room) for key, item in list(one.items())[:40]}
        if isinstance(one, list):
            return [cut(item, room) for item in one[:40]]
        return one
    for room in (2000, 500, 100, 20):
        text = json.dumps(cut(value, room), ensure_ascii=False, separators=(",", ":"), default=str)
        if len(text) <= limit:
            return text
    return json.dumps({"note": "Too long to keep."})
