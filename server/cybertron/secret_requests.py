"""``secret_http_request``: a program uses a secret of a resource without getting it (SPEC section 15).

The program says which resource, which of its variables and what to ask for; this server puts the value into the
request, sends it, and gives back the answer without the value. The value can go to one place only: the web address
that the user has written into the resource (scheme, host and port). Redirects are reported and not followed.

What a program may reach does not get wider by this. The request leaves from this server and so passes the firewall
of the program; therefore the same is checked here: no public address when its internet access is off, an address of
the local network only when the program's list has it, and never this machine. The addresses are looked up once,
checked, and then used, so that a name cannot mean another machine a moment later.

Access is looked up in the database for every call. Nothing here remembers a secret.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import re
import socket
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import quote, urlencode, urljoin, urlsplit, urlunsplit

import aiohttp

from cybertron_common import localnet
from cybertron_common.redact import MIN_VALUE, closed, escapes, forms, is_plain_name

from . import __version__, api_resources, portguard, serialize, vault

NAME = "secret_http_request"
METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")
MAX_BODY = 1024 * 1024
MAX_ANSWER = 2 * 1024 * 1024        # read
MAX_SHOWN = 60000                   # given to the program
MAX_HEADERS = 40
TIMEOUT_DEFAULT, TIMEOUT_MAX = 30, 120
_TOKEN = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]{1,64}")
# Set by this server, or they would change who gets the request or where it ends.
_NOT_YOURS = frozenset(("host", "content-length", "transfer-encoding", "connection", "upgrade", "te", "trailer", "expect", "keep-alive",
                        "accept-encoding", "forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip",
                        "x-http-method-override", "x-method-override", "x-original-url", "x-rewrite-url",
                        # A piece from the middle of an answer can begin or end inside a secret, and nobody would see that it is one.
                        "range", "if-range", "request-range", "x-range"))
_SHOWN_HEADERS = re.compile(r"content-type|location|link|retry-after|etag|last-modified|x-request-id|(?:x-)?ratelimit-[a-z-]+|x-total-count")
_SCHEME = re.compile(r"\s*(?:bearer|basic|token|apikey|digest)\s+\S", re.I)
# Of other character sets the same bytes could be read as something else, and turned back by the program.
_CHARSETS = frozenset(("utf-8", "utf8", "us-ascii", "ascii", "iso-8859-1", "latin-1", "latin1", "windows-1252", "cp1252"))
_BLOCKED = [ipaddress.ip_network(net) for net in localnet.BLOCKED_V4 + localnet.BLOCKED_V6]

TOOL = {"type": "function", "function": {
    "name": NAME,
    "description": (
        "Send an HTTP request to one of your resources with one of its secrets (API key, token, password) in it, without "
        "seeing the secret: name the variable, and the server puts its value in. Prefer this to a shell command for every "
        "resource whose location is a web address; for variables marked as kept by the server it is the only way. It "
        "only goes to the address of the resource (same scheme, host and port), and redirects are not followed. The "
        "answer comes back as text, with the value of the secret taken out."),
    "parameters": {"type": "object", "additionalProperties": False, "required": ["resource", "url", "auth"], "properties": {
        "resource": {"type": "string", "description": "Name of the resource exactly as listed under Resources."},
        "method": {"type": "string", "enum": list(METHODS), "description": "Default GET."},
        "url": {"type": "string", "description": "Full address, or a path such as /v1/items?limit=5 on the address of the resource."},
        "auth": {"type": "object", "additionalProperties": False, "required": ["type", "variable"], "properties": {
            "type": {"type": "string", "enum": ["bearer", "basic", "header", "query"],
                     "description": "bearer: 'Authorization: Bearer <value>'. basic: user name and password. header: the value "
                                    "in the header 'name'. query: the value in the parameter 'name' of the address."},
            "variable": {"type": "string", "description": "The variable with the secret (for basic: the password)."},
            "name": {"type": "string", "description": "For header and query: the name of the header or parameter."},
            "prefix": {"type": "string", "description": "For header: text before the value, for example 'Token '."},
            "username": {"type": "string", "description": "For basic: the user name, if it is not in a variable."},
            "username_variable": {"type": "string", "description": "For basic: the variable with the user name."}}},
        "headers": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Other headers. No secrets."},
        "body": {"type": "string", "description": "The body as text, for example JSON. Set Content-Type in headers; JSON is the default."},
        "timeout_s": {"type": "integer", "description": "Default 30, at most 120."}}}}}


class RequestRefused(Exception):
    """The text is for the program."""


def origin(url: str) -> tuple[str, str, int] | None:
    """(scheme, host, port) of a web address that requests can go to; None when it is not one."""
    try:
        parts = urlsplit(str(url or "").strip())
        port = parts.port
    except ValueError:
        return None
    scheme, host = parts.scheme.lower(), (parts.hostname or "").lower().rstrip(".")
    if scheme not in ("http", "https") or not host or parts.username is not None or parts.password is not None:
        return None
    if "%" in host or "\\" in parts.netloc or not re.fullmatch(r"[a-z0-9._:\-\u0080-\U0010ffff]+", host):
        return None
    with_port = port if port is not None else (443 if scheme == "https" else 80)
    return (scheme, host, with_port) if with_port else None


def _resources(ctx: Any, program_id: int) -> list[dict]:
    """What the program has now: its own first, then the shared ones it may use."""
    rows = [*ctx.db.q("SELECT * FROM resources WHERE program_id=? ORDER BY id", (program_id,)),
            *api_resources.shared_rows_for(ctx, program_id)]
    return [row for row in rows if row["kind"] != "mcp" and origin(row["location"]) and serialize.loads(row["env"], {})]


def usable(ctx: Any, program_id: int) -> bool:
    return bool(_resources(ctx, program_id))


def address_of(ctx: Any, program_id: Any, name: Any) -> str:
    """Where a request with the secrets of this resource goes: for the rules of the user. "" when there is no such resource."""
    row = next((row for row in _resources(ctx, program_id) if row["name"] == name), None)
    place = origin(row["location"]) if row is not None else None
    return "%s://%s:%d/" % (place[0], "[%s]" % place[1] if ":" in place[1] else place[1], place[2]) if place else ""


@dataclass
class Plan:
    """A request that is allowed, without the values: they are read when it is sent."""
    resource: dict
    grant: str                  # what "Always allow" stands for
    origin: tuple[str, str, int]
    method: str
    url: str
    headers: dict[str, str]
    body: bytes | None
    auth: dict
    timeout: int


def _text(value: Any, what: str, limit: int) -> str:
    if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise RequestRefused("%s must be one line of text." % what)
    return value


def plan(ctx: Any, program_id: int, args: dict) -> Plan:
    """Checks everything that can be checked before the user is asked. Raises RequestRefused."""
    rows = _resources(ctx, program_id)
    wanted = args.get("resource")
    row = next((row for row in rows if row["name"] == wanted), None)
    if row is None:
        raise RequestRefused("You have no resource named %r with a web address and variables. Possible: %s." % (
            wanted, ", ".join(row["name"] for row in rows) or "none"))
    place = origin(row["location"])
    assert place is not None
    raw = _text(args.get("url"), "url", 8000).strip()
    base = "%s://%s/" % (urlsplit(row["location"].strip()).scheme, urlsplit(row["location"].strip()).netloc)
    url = raw if re.match(r"[A-Za-z][A-Za-z0-9+.-]*:", raw) else urljoin(base, "/" + raw.lstrip("/"))
    if "\\" in url or " " in url or origin(url) != place:
        raise RequestRefused("Not sent: the secrets of %r only go to %s://%s:%d, the address of the resource. The user can "
                             "change it." % (row["name"], *place))
    method = str(args.get("method") or "GET").upper()
    if method not in METHODS:
        raise RequestRefused("method must be one of: %s." % ", ".join(METHODS))
    auth = _auth(args.get("auth"), serialize.loads(row["env"], {}))
    given = args.get("headers") or {}
    if not isinstance(given, dict) or len(given) > MAX_HEADERS:
        raise RequestRefused("headers must be an object of header names and texts.")
    headers: dict[str, str] = {}
    taken = {"authorization"} if auth["type"] in ("bearer", "basic") else {auth["name"].lower()} if auth["type"] == "header" else set()
    for name, value in given.items():
        if not isinstance(name, str) or not _TOKEN.fullmatch(name):
            raise RequestRefused("%r is not the name of a header." % (name,))
        if name.lower() in _NOT_YOURS or name.lower().startswith("proxy-"):
            raise RequestRefused("The header %s cannot be set." % name)
        if name.lower() in taken:
            raise RequestRefused("The header %s is there twice, or it is the one that auth sets." % name)
        taken.add(name.lower())
        headers[name] = _text(value, "The header " + name, 8000)
    body = args.get("body")
    if body is not None and not isinstance(body, str):
        body = json.dumps(body, ensure_ascii=False)
    data = body.encode("utf-8", "replace") if body else None
    if data is not None and len(data) > MAX_BODY:
        raise RequestRefused("The body is larger than %d bytes." % MAX_BODY)
    if data is not None and method in ("GET", "HEAD"):
        raise RequestRefused("%s has no body." % method)
    if data is not None and "content-type" not in taken:
        headers["Content-Type"] = "application/json"
    try:
        timeout = max(1, min(int(args.get("timeout_s") or TIMEOUT_DEFAULT), TIMEOUT_MAX))
    except (TypeError, ValueError):
        raise RequestRefused("timeout_s must be a number.") from None
    if auth["type"] == "query" and any(part.partition("=")[0] in (auth["name"], quote(auth["name"])) for part in urlsplit(url).query.split("&")):
        raise RequestRefused("The address has the parameter %s already; auth sets it." % auth["name"])
    return Plan(row, grant_of(row, place), place, method, url, headers, data, auth, timeout)


def _auth(auth: Any, env: dict) -> dict:
    if not isinstance(auth, dict) or auth.get("type") not in ("bearer", "basic", "header", "query"):
        raise RequestRefused("auth needs a type: bearer, basic, header or query.")
    out = {"type": auth["type"]}
    for key in ("variable", "username_variable"):
        if key == "username_variable" and (auth["type"] != "basic" or not auth.get(key)):
            continue
        if auth.get(key) not in env:
            raise RequestRefused("This resource has no variable %r. It has: %s." % (auth.get(key), ", ".join(env)))
        if vault.unreadable(env[auth[key]]):
            raise RequestRefused("The stored secrets are locked at the moment, so nothing can be sent. The user sees under "
                                 "Settings > Stored secrets what to do.")
        out[key] = auth[key]
    if auth["type"] in ("header", "query"):
        name = auth.get("name")
        good = isinstance(name, str) and (_TOKEN.fullmatch(name) if auth["type"] == "header" else re.fullmatch(r"[\w.\-\[\]]{1,64}", name))
        if not good or (auth["type"] == "header" and (name.lower() in _NOT_YOURS or name.lower().startswith("proxy-"))):
            raise RequestRefused("auth needs the name of the %s." % ("header" if auth["type"] == "header" else "parameter"))
        out["name"] = name
    if auth["type"] == "header":
        out["prefix"] = _text(auth.get("prefix") or "", "auth.prefix", 100)
    if auth["type"] == "basic" and "username_variable" not in out:
        out["username"] = _text(auth.get("username") or "", "auth.username", 200)
        if ":" in out["username"]:
            raise RequestRefused("A user name cannot have a colon in it.")
    return out


def grant_of(row: dict, place: tuple[str, str, int]) -> str:
    """"Always allow" is for one resource at one address. The id alone would not do: SQLite gives it out again."""
    mark = hashlib.sha256(json.dumps([row["name"], row["program_id"] or 0, *place]).encode()).hexdigest()[:12]
    return "%s@%d-%s" % (NAME, row["id"], mark)


def is_grant(name: str) -> bool:
    return name.startswith(NAME + "@")


def grants(ctx: Any, program_id: int) -> set[str]:
    """Every "Always allow" that stands for something the program still has."""
    return {grant_of(row, origin(row["location"])) for row in _resources(ctx, program_id)}


def audit_entry(request: Plan) -> dict:
    parts = urlsplit(request.url)
    return {"resource": request.resource["name"], "method": request.method, "origin": "%s://%s:%d" % request.origin,
            "path": parts.path[:500], "auth": request.auth["type"],
            "variables": [request.auth[key] for key in ("username_variable", "variable") if key in request.auth]}


# -- where it may go -------------------------------------------------------------------------------------------
def _plain(ip: Any) -> Any:
    return ip.ipv4_mapped if ip.version == 6 and ip.ipv4_mapped is not None else ip


def refused_address(program: dict, address: str, port: int) -> str:
    """Why this program may not reach this address; "" when it may."""
    ip = _plain(ipaddress.ip_address(address.split("%", 1)[0]))
    if ip.is_loopback or ip.is_unspecified or portguard.is_own_address(ip):
        return "its address is this machine itself"
    if ip.is_multicast or any(ip.version == net.version and ip in net for net in _BLOCKED):
        for entry in serialize.local_network(program):
            try:
                net, only = localnet.parse_entry(entry)
            except localnet.LocalNetError:
                continue
            if ip.version == net.version and ip in net and only in (None, port):
                return ""
        return "%s is in the local network, and the user has not allowed it (Local network access in your settings)" % ip
    if not program.get("allow_internet"):
        return "your internet access is switched off"
    return ""


async def _addresses(host: str, port: int) -> list[str]:
    try:
        return [str(ipaddress.ip_address(host))]
    except ValueError:
        pass
    found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(entry[4][0]) for entry in found))


class _Pinned(aiohttp.abc.AbstractResolver):
    """Gives out the addresses that were checked, whatever the name means by now."""

    def __init__(self, addresses: list[str]):
        self.addresses = addresses

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[Any]:
        return [{"hostname": host, "host": address, "port": port, "family": socket.AF_INET6 if ":" in address else socket.AF_INET,
                 "proto": 0, "flags": socket.AI_NUMERICHOST} for address in self.addresses]

    async def close(self) -> None:
        pass


# -- sending -----------------------------------------------------------------------------------------------------
def _with_secret(request: Plan, env: dict) -> tuple[str, dict[str, str], list[str]]:
    """(the address, the headers, everything that must not come back)"""
    auth, headers, url = request.auth, dict(request.headers), request.url
    value, hide = str(env[auth["variable"]]), []
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise RequestRefused("The value of %s cannot be sent in a request." % auth["variable"])
    if auth["type"] == "bearer":
        headers["Authorization"] = "Bearer " + value
    elif auth["type"] == "header":
        headers[auth["name"]] = auth["prefix"] + value
    elif auth["type"] == "basic":
        user = str(env[auth["username_variable"]]) if "username_variable" in auth else auth["username"]
        blob = base64.b64encode(("%s:%s" % (user, value)).encode("utf-8")).decode("ascii")
        headers["Authorization"] = "Basic " + blob
        hide.append(blob)
        if not is_plain_name(auth.get("username_variable", "USER")):
            hide.append(user)                   # some services take the key as the user name
    else:
        parts = urlsplit(url)
        extra = urlencode({auth["name"]: value})
        url = urlunsplit(parts._replace(query=parts.query + "&" + extra if parts.query else extra, fragment=""))
        hide.append(extra.partition("=")[2])
    return url, headers, [value, *hide]


def _hidden_forms(hide: list[str]) -> list[str]:
    """The secret that was sent goes also when it is too short for a ``Redactor``: this answer can have it in it."""
    hide = [*hide, *(value.strip() for value in hide), *(value.split(None, 1)[1].strip() for value in hide if _SCHEME.match(value))]
    found = {form for value in hide if len(value) >= 3 for form in (forms(value) if len(value) >= MIN_VALUE else escapes(value))}
    return sorted(found, key=len, reverse=True)


def _cleaner(hidden: list[str], more: Callable[[str], str]) -> Callable[[str], str]:
    def clean(text: str) -> str:
        text = more(text)
        for form in hidden:
            text = text.replace(form, "[secret hidden]")
        return text
    return clean


async def send(ctx: Any, program: dict, request: Plan) -> dict:
    """The result of the tool. Raises RequestRefused when nothing was sent."""
    _, host, port = request.origin
    try:
        addresses = await asyncio.wait_for(_addresses(host, port), 15)
    except (OSError, UnicodeError, asyncio.TimeoutError):
        addresses = []
    # Once more, because the user may have been asked in between, and that can take a day. After the name was looked up,
    # which takes seconds: from here to the request nothing is waited for, so what was taken away is not used.
    row = ctx.db.one("SELECT * FROM resources WHERE id=?", (request.resource["id"],))
    now = next((one for one in _resources(ctx, program["id"]) if row is not None and one["id"] == row["id"]), None)
    if now is None or grant_of(now, origin(now["location"]) or request.origin) != request.grant:
        raise RequestRefused("Not sent: you have no access to this resource any more, or it was changed.")
    env = serialize.loads(now["env"], {})
    _auth({**request.auth}, env)
    program = ctx.db.one("SELECT * FROM programs WHERE id=?", (program["id"],)) or {}
    if not addresses:
        raise RequestRefused("Not sent: the name %s was not found." % host)
    for address in addresses:
        why = refused_address(program, address, port)
        if why:
            raise RequestRefused("Not sent to %s: %s." % (host, why))
    url, headers, hide = _with_secret(request, env)
    guard, hidden = getattr(ctx, "guard", None), _hidden_forms(hide)
    clean = _cleaner(hidden, (lambda text: guard.text(text, program["id"])) if guard is not None else (lambda text: text))

    def clean_open(text: str) -> str:       # an answer that was not read to its end can end in the middle of a secret
        text = closed(clean(text), hidden)
        return guard.of(program["id"]).closed(text) if guard is not None else text
    headers.setdefault("User-Agent", "cybertron/%s" % __version__)
    headers["Accept-Encoding"] = "identity"
    connector = aiohttp.TCPConnector(resolver=_Pinned(addresses), use_dns_cache=False, force_close=True)
    try:
        async with aiohttp.ClientSession(connector=connector, cookie_jar=aiohttp.DummyCookieJar(), trust_env=False) as session:
            async with session.request(request.method, url, data=request.body, headers=headers, allow_redirects=False,
                                       timeout=aiohttp.ClientTimeout(total=request.timeout)) as answer:
                data, complete = await _read(answer)
                return _result(answer, data, complete, clean, clean if complete else clean_open)
    except asyncio.TimeoutError:
        return {"ok": False, "text": "%s did not answer within %d seconds. The request may have arrived." % (host, request.timeout)}
    except aiohttp.ClientConnectorCertificateError:
        return {"ok": False, "text": "Not sent: the certificate of %s could not be verified." % host}
    except (aiohttp.ClientError, OSError, ValueError) as exc:      # their text can have the address in it, with a secret
        return {"ok": False, "text": "The request to %s failed (%s)." % (host, type(exc).__name__)}


async def _read(answer: aiohttp.ClientResponse) -> tuple[bytes, bool]:
    data = bytearray()
    async for chunk in answer.content.iter_any():
        data += chunk
        if len(data) > MAX_ANSWER:
            return bytes(data[:MAX_ANSWER]), False
    return bytes(data), True


def _result(answer: aiohttp.ClientResponse, data: bytes, complete: bool, clean: Callable[[str], str],
            clean_body: Callable[[str], str]) -> dict:
    lines = ["HTTP %d %s" % (answer.status, clean(answer.reason or ""))]
    lines += ["%s: %s" % (name, clean(value)[:1000]) for name, value in answer.headers.items() if _SHOWN_HEADERS.fullmatch(name.lower())]
    if 300 <= answer.status < 400 and "Location" in answer.headers:
        lines.append("(The redirect was not followed. If it stays at the address of the resource, ask for it yourself.)")
    if answer.status == 206 or "Content-Range" in answer.headers:       # not asked for (_NOT_YOURS), and sent all the same
        body = "(Only a part of the answer came. It is not shown, because a secret at its edge could not be recognised.)"
    elif b"\0" in data[:4096]:
        body = "(%d bytes that are not text)" % len(data)
    else:
        charset = (answer.charset or "utf-8").lower()
        text = data.decode(charset if charset in _CHARSETS else "utf-8", "replace")
        body = clean_body(text)
        if len(body) > MAX_SHOWN or not complete:
            body = body[:MAX_SHOWN] + "\n\n[... the rest of the answer was cut; ask for less at a time ...]"
    text = "\n".join(lines) + "\n\n" + (body if body.strip() else "(no body)")
    # Headers can have bytes in them that are no text, and the database takes none of those.
    return {"ok": answer.status < 400, "text": text.encode("utf-8", "replace").decode("utf-8")}
