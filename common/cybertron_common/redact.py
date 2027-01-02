"""Takes the values of known secrets out of text (SPEC section 4.7). The server does it with whatever it stores, shows
or logs; programd with the terminal log on a program's desktop.

It finds a secret as it is, and as it looks inside JSON, in a URL, in base64 and in hexadecimal digits. It is a net
below the other measures, not a wall: who wants to get a secret out of a program that has it can write it backwards.
Nothing shorter than MIN_VALUE characters is looked for, and no everyday word, host name or path: those would damage
text that has nothing to do with a secret.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import html
import json
import re
from typing import Any, Iterable, Mapping
from urllib.parse import quote, quote_plus, unquote, urlsplit

MIN_VALUE = 8
MIN_LINE = 16               # one line of a longer secret (a private key)
MIN_PIECE = 10              # of base64: the characters at both ends depend on what is next to the secret
PART = " part"
MIN_CUT = 6                 # so much of a secret right next to a place where a text was cut is taken out too
MAX_CUTS = 32               # from both ends of a text; the server makes a few, and somebody else could write thousands

_SECRET_NAME = re.compile(r"SECRET|TOKEN|KEY|PASS|PWD|PW$|PIN$|CREDENTIAL|CREDS|AUTH|PRIVATE|SIGNATURE|SALT|WEBHOOK|DSN|COOKIE|SESSION|CERT|OTP|SEED|BEARER")
_PLAIN_NAME = re.compile(
    r"(?:^|_)(?:USER|USERNAME|LOGIN|ACCOUNT|EMAIL|HOST|HOSTNAME|SERVER|PORT|REGION|ZONE|URL|URI|ENDPOINT|DOMAIN|ORIGIN|BASE|DATABASE|"
    r"DBNAME|DB|SCHEMA|TABLE|BUCKET|NAME|ID|ORG|ORGANIZATION|PROJECT|TEAM|TENANT|WORKSPACE|MODEL|PATH|DIR|FILE|FOLDER|ROOT|SCHEME|PROTOCOL|"
    r"VERSION|ENV|ENVIRONMENT|STAGE|MODE|LEVEL|LANG|LANGUAGE|LOCALE|TZ|TIMEZONE|DEBUG|ENABLED|TIMEOUT|FORMAT|TYPE|DRIVER|ADAPTER|"
    r"CHANNEL|BRANCH|REPO|REPOSITORY)\d*$")
_PLAIN_HEADERS = frozenset((
    "accept", "accept-language", "user-agent", "content-type", "referer", "origin", "cache-control", "anthropic-version",
    "anthropic-beta", "openai-beta", "openai-organization", "openai-project", "http-referer", "x-title", "x-request-id", "x-client-name"))
_EVERYDAY = frozenset((
    "password", "passwort", "changeme", "username", "disabled", "required", "optional", "undefined", "localhost", "127.0.0.1",
    "production", "development", "staging", "testing", "default", "postgres", "postgresql", "database", "standard", "internal",
    "external", "administrator", "anonymous", "readonly", "read-only", "read-write", "utf-8", "us-east-1", "eu-west-1"))
_PATH = re.compile(r"(?:~|/(?:home|root|etc|opt|var|usr|run|tmp|srv|mnt|media|data))(?:/[^/\s]+)+/?")
# What the server and programd write where they have cut a text (the same marks as in team_tools.py).
_CUT = re.compile(r"(?:\[\.\.\.|\u2026 \[)[^\n\[\]]{0,400}\]")
_CUT_WORDS = re.compile(r"cut|clipped|dropped|omitted|truncated|not shown")
_SPACE = re.compile(r"\s*")
_WORD = re.compile(r"[a-z]+|[A-Z]+|[A-Z][a-z]+|\d{1,9}")


# -- which values are secrets --------------------------------------------------------------------------
def _add(found: dict[str, str], value: str, name: str, minimum: int = MIN_VALUE) -> None:
    value = value.strip()
    if len(value) >= minimum and value.lower() not in _EVERYDAY and len(set(value)) > 2:
        found.setdefault(value, name)


def _add_secret(found: dict[str, str], value: str, name: str) -> None:
    """The value, and the parts of it that are secret by themselves. Those are called "NAME part": a text with the
    name alone stands for the whole value (``fill_in``)."""
    _add(found, value, name)
    name = name if name.endswith(PART) else name + PART
    scheme, _, rest = value.strip().partition(" ")
    if scheme.lower() in ("bearer", "basic", "token", "apikey", "digest") and rest:
        _add(found, rest, name)
        if scheme.lower() == "basic":
            try:
                _add(found, base64.b64decode(rest, validate=True).decode("utf-8").partition(":")[2], name)
            except (binascii.Error, ValueError):
                pass
    lines = value.splitlines()
    if len(lines) > 1:
        for line in lines:
            if not line.startswith("-----"):
                _add(found, line, name, MIN_LINE)


def _url_password(value: str) -> tuple[bool, list[str]]:
    """(is it a URL, the passwords in it)"""
    try:
        parts = urlsplit(value.strip())
        if "://" not in value or not parts.scheme or any(c.isspace() for c in value.strip()):
            return False, []
        password = parts.password
    except ValueError:
        return False, []
    return True, [password, unquote(password)] if password else []


def is_plain_name(name: str) -> bool:
    """A variable that is called like a user, a host or something else that is no secret."""
    return bool(_PLAIN_NAME.search(name.upper())) and not _SECRET_NAME.search(name.upper())


def secret_values(variables: Mapping[str, Any], found: dict[str, str] | None = None) -> dict[str, str]:
    """``{value: name}`` of the variables that hold a secret. A variable of a resource can also be a user name, a
    host or a region: what its name and its form say decides, and in doubt it is a secret."""
    found = {} if found is None else found
    for name, value in variables.items():
        name, value = str(name), str(value if value is not None else "")
        secret = bool(_SECRET_NAME.search(name.upper()))
        is_url, passwords = _url_password(value)
        for password in passwords:
            _add(found, password, name + PART)
        if is_url:
            # An address is everywhere. One that is a secret itself (a webhook) has a name that says so.
            if secret and not passwords:
                _add_secret(found, value, name)
            continue
        if _PATH.fullmatch(value.strip()):
            continue
        data = None
        if value.lstrip().startswith("{"):
            with contextlib.suppress(ValueError, RecursionError):
                data = json.loads(value)
        if isinstance(data, dict):              # the key file of a service account
            for one in secret_values({str(key): one for key, one in data.items() if isinstance(one, str)}):
                found.setdefault(one, name + PART)
        elif not secret and (_PLAIN_NAME.search(name.upper()) or _WORD.fullmatch(value.strip())):
            continue
        _add_secret(found, value, name)
    return found


def fill_in(value: Any, variables: Mapping[str, str]) -> Any:
    """The other way round, in the arguments of a tool: ``[secret NAME hidden]`` becomes the value of the variable.
    So a program that was shown a file without its secrets can write it back whole."""
    if isinstance(value, str):
        return re.sub(r"\[secret ([A-Z_][A-Z0-9_]*) hidden\]", lambda m: variables.get(m.group(1), m.group()), value)
    if isinstance(value, dict):
        return {key: fill_in(one, variables) for key, one in value.items()}
    return [fill_in(one, variables) for one in value] if isinstance(value, list) else value


def header_values(headers: Mapping[str, Any], found: dict[str, str] | None = None) -> dict[str, str]:
    found = {} if found is None else found
    for name, value in headers.items():
        if str(name).lower() not in _PLAIN_HEADERS:
            _add_secret(found, str(value), str(name))
    return found


# -- how a secret can look ------------------------------------------------------------------------------
def _base64_pieces(data: bytes) -> Iterable[str]:
    """What is always the same when the data stands anywhere in something that is encoded as a whole."""
    for shift in range(3):
        text = base64.b64encode(b"\0" * shift + data).decode("ascii").rstrip("=")
        first = (0, 2, 3)[shift]
        last = (shift + len(data)) * 8 // 6
        if last - first >= MIN_PIECE:
            yield text[first:last]


def escapes(value: str) -> set[str]:
    """As it is, and as it looks where some of its characters cannot stand as they are."""
    out = {value}
    for text in (json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1]):
        marked = text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
        for one in (text, marked):                               # what PHP, Go and others do by themselves
            out |= {one, one.replace("/", "\\/")}
    out |= {json.dumps(one)[1:-1] for one in tuple(out)}          # JSON in a field of JSON
    for text in (quote(value, safe=""), quote(value), quote_plus(value)):
        out |= {text, re.sub(r"%[0-9A-F]{2}", lambda m: m.group().lower(), text)}
    marked = html.escape(value, quote=False)
    out |= {marked, html.escape(value), marked.replace('"', "&#34;").replace("'", "&#39;"), marked.replace('"', "&quot;").replace("'", "&#39;"),
            marked.replace('"', "&quot;").replace("'", "&#039;"), marked.replace('"', "&quot;")}
    return out


def forms(value: str) -> set[str]:
    data = value.encode("utf-8", "replace")
    out = escapes(value) | {data.hex(), data.hex().upper()}
    for piece in _base64_pieces(data):
        out |= {piece, piece.replace("+", "-").replace("/", "_")}
    return out


def marker(name: str, encoded: bool = False) -> str:
    name = re.sub(r"[^\w.-]+", "_", name)[:80].strip("_")
    return "[secret %shidden%s]" % (name + " " if name else "", ", encoded" if encoded else "")


def closed(text: str, marks: Iterable[str]) -> str:
    return text[:Stream(dict.fromkeys(sorted(marks, key=len, reverse=True), ""))._open_from(text)]


class Redactor:
    """``secrets``: ``{value: name}``; the name is shown in place of the value, "" shows none. ``cut``: those of which
    also a piece next to a cut is taken out. Only for a reader who can have the whole value anyway: somebody else could
    write a guess next to the words of a cut, see whether it disappears, and go on with the next letter."""

    def __init__(self, secrets: Mapping[str, str], cut: Iterable[str] = ()):
        found: dict[str, str] = {}
        for value, name in sorted(secrets.items(), key=lambda item: -len(item[0])):
            for form in forms(value):
                found.setdefault(form, marker(name, form != value))
        # The longest first: one that contains another is replaced whole.
        self._marks = dict(sorted(found.items(), key=lambda item: -len(item[0])))
        self._cut = sorted(cut, key=len, reverse=True)

    def __bool__(self) -> bool:
        return bool(self._marks)

    @property
    def whole(self) -> "Redactor":
        """The same, but only for whole values."""
        if not self._cut:
            return self
        new = Redactor({})
        new._marks = self._marks
        return new

    def closed(self, text: str) -> str:
        """Of a text that goes on where nobody sees it: without what could be the beginning of a secret at its end."""
        return closed(text, self._marks)

    def found_in(self, text: str) -> bool:
        return any(form in text for form in self._marks)

    def text(self, text: str) -> str:
        if not self._marks or len(text) < MIN_CUT:
            return text
        here = [form for form in self._marks if form in text]
        if here:
            text = re.sub("|".join(map(re.escape, here)), lambda match: self._marks[match.group()], text)
        return self._next_to_cuts(text) if self._cut and ("[..." in text or "\u2026 [" in text) else text

    def _next_to_cuts(self, text: str) -> str:
        cuts = [cut for cut in _CUT.finditer(text) if _CUT_WORDS.search(cut.group())]
        if len(cuts) > 2 * MAX_CUTS:
            cuts = cuts[:MAX_CUTS] + cuts[-MAX_CUTS:]
        out, at = [], 0
        for cut in cuts:
            if cut.start() < at:
                continue
            before = text[at:cut.start()]
            end = len(before.rstrip())
            size = max((self._overlap(before[:end], value) for value in self._cut), default=0)
            out += [before[:end - size] + "[secret hidden]" + before[end:] if size else before, cut.group()]
            at = cut.end()
            start = _SPACE.match(text, at).end()        # type: ignore[union-attr]
            size = max((self._overlap(value, text[start:start + len(value)]) for value in self._cut), default=0)
            if size:
                out += [text[at:start], "[secret hidden]"]
                at = start + size
        return "".join(out) + text[at:]

    @staticmethod
    def _overlap(left: str, right: str) -> int:
        """How many characters at the end of ``left`` are the beginning of ``right``, from MIN_CUT on."""
        first = right[:MIN_CUT]
        if len(first) < MIN_CUT:
            return 0
        at = left.find(first, max(0, len(left) - len(right)))
        while at >= 0:
            if right.startswith(left[at:]):
                return len(left) - at
            at = left.find(first, at + 1)
        return 0

    def value(self, value: Any) -> Any:
        """Every text in a JSON-like value; names of fields stay. The same object when nothing was found."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            new: Any = {key: self.value(one) for key, one in value.items()}
            return new if any(new[key] is not value[key] for key in value) else value
        if isinstance(value, (list, tuple)):
            new = [self.value(one) for one in value]
            return new if any(a is not b for a, b in zip(new, value)) else value
        return value

    def stream(self) -> "Stream":
        return Stream(self._marks)

    def byte_stream(self) -> "ByteStream":
        return ByteStream({form.encode("utf-8", "replace").decode("latin-1"): mark for form, mark in self._marks.items()})


class Stream:
    """For text that arrives in pieces: what could be the beginning of a secret is held back until it is clear."""

    def __init__(self, marks: Mapping[str, str]):
        self._marks = marks
        self._longest = len(next(iter(marks), ""))
        self._by_first: dict[str, list[str]] = {}
        for form in marks:
            self._by_first.setdefault(form[0], []).append(form)
        self._held = ""

    def feed(self, text: str) -> str:
        if not self._marks:
            return text
        return self._out(self._held + text, last=False)

    def flush(self) -> str:
        return self._out(self._held, last=True) if self._held else ""

    def _out(self, text: str, last: bool) -> str:
        cut = len(text) if last else self._open_from(text)
        here = [form for form in self._marks if form in text]
        out, at = [], 0
        for match in re.finditer("|".join(map(re.escape, here)), text) if here else ():
            if match.start() >= cut:
                break
            out += [text[at:match.start()], self._marks[match.group()]]
            at = match.end()
            cut = max(cut, at)
        self._held = text[cut:]
        return "".join(out) + text[at:cut]

    def _open_from(self, text: str) -> int:
        """Where the earliest beginning of a secret starts that is not complete yet."""
        for at in range(max(0, len(text) - self._longest + 1), len(text)):
            size = len(text) - at
            if any(len(form) > size and text.startswith(form[:min(size, 8)], at) and form.startswith(text[at:]) for form in self._by_first.get(text[at], ())):
                return at
        return len(text)


class ByteStream(Stream):
    """The same for bytes, which can end in the middle of a character."""

    def feed(self, data: bytes) -> bytes:       # type: ignore[override]
        return super().feed(data.decode("latin-1")).encode("latin-1", "replace") if self._marks else data

    def flush(self) -> bytes:                   # type: ignore[override]
        return super().flush().encode("latin-1", "replace")
