"""Host header allow-list: the defence against DNS rebinding.

The Origin check and the CSRF header only compare a request with the Host it was sent to. A page
on ``http://rebind.attacker.example:7717`` whose name is re-pointed at this machine is therefore
"same-origin" with the control server unless the server refuses names it does not go by. A
rebinding attack needs a DNS *name*, so the policy is:

* any IP literal is accepted (``10.0.0.5:7717``, ``127.0.0.1:7717``, ``[::1]:7717``): the
  machine's addresses change with DHCP / WSL NAT / port forwards and need no enumeration;
* ``localhost`` and ``*.localhost`` (resolved locally by browsers, never through DNS);
* the machine's own host name (``socket.gethostname()``, also as ``<name>.local`` for mDNS);
* names listed in ``CYBERTRON_ALLOWED_HOSTS`` (comma separated, in /etc/cybertron/cybertron.env),
  for a reverse proxy or a custom DNS name. An entry starting with a dot allows every
  sub-domain (``.grid.example.com``).

Everything else, on every path (pages, static files, /api, the VNC WebSocket), is answered with
``421 Misdirected Request`` before any other processing.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
from typing import Iterable

from aiohttp import web

log = logging.getLogger("cybertron.host")

ENV_VAR = "CYBERTRON_ALLOWED_HOSTS"
_NAME_RE = re.compile(r"^(?=.{1,253}$)[a-z0-9_]([a-z0-9_-]{0,62})(\.[a-z0-9_]([a-z0-9_-]{0,62}))*$")
_PORT_RE = re.compile(r"^[0-9]{1,5}$")


def split_host(header: str | None) -> str | None:
    """The host part of a Host header value, lower-cased, without port, brackets or a trailing
    dot. None when the value is missing or malformed."""
    if not header:
        return None
    value = header.strip().lower()
    if not value or len(value) > 300 or any(c.isspace() or c in "/\\@?#," for c in value):
        return None
    if value.startswith("["):
        end = value.find("]")
        if end < 0:
            return None
        host, rest = value[1:end], value[end + 1:]
        if rest and not (rest.startswith(":") and _PORT_RE.match(rest[1:])):
            return None
        if ":" not in host:
            return None                      # brackets are for IPv6 literals only
        return host
    if value.count(":") > 1:
        return None                          # unbracketed IPv6 is not a valid Host
    host, sep, port = value.partition(":")
    if sep and not _PORT_RE.match(port):
        return None
    if host.endswith("."):
        host = host[:-1]
    return host or None


def is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)       # strict: dotted quad or IPv6, no 2130706433 / 0x7f.1 forms
    except ValueError:
        return False
    return True


def machine_names() -> set[str]:
    """Names this machine answers to. Looked up once at startup, without touching DNS."""
    names: set[str] = set()
    try:
        host = socket.gethostname().strip().lower().rstrip(".")
    except OSError:
        host = ""
    # Only the configured host name: socket.getfqdn() would do a blocking (and on a machine with
    # broken DNS, slow) resolver round-trip at startup, and a resolver answer is not something to
    # build an allow-list from. A DNS name the machine is known by goes into CYBERTRON_ALLOWED_HOSTS.
    for name in [host]:
        if not name or is_ip_literal(name) or not _NAME_RE.match(name):
            continue
        names.add(name)
        short = name.split(".", 1)[0]
        names.add(short)
        names.add(short + ".local")
    # Never let a machine that is literally called e.g. "com" widen the policy by suffix: these
    # are exact names only.
    return names


def parse_allowed(value: str | None) -> tuple[set[str], tuple[str, ...]]:
    """``CYBERTRON_ALLOWED_HOSTS`` -> (exact names, dot-prefixed suffixes). Entries may carry a
    scheme or port (``https://grid.example.com:8443``); both are ignored."""
    exact: set[str] = set()
    suffixes: list[str] = []
    for raw in (value or "").replace(";", ",").split(","):
        entry = raw.strip().lower()
        if not entry:
            continue
        if "://" in entry:
            entry = entry.split("://", 1)[1]
        entry = entry.split("/", 1)[0]
        wildcard = entry.startswith(".") or entry.startswith("*.")
        entry = entry.lstrip("*").lstrip(".")
        host = split_host(entry)
        if host is None or not (_NAME_RE.match(host) or is_ip_literal(host)):
            log.warning("%s: ignoring invalid entry %r", ENV_VAR, raw.strip())
            continue
        if wildcard:
            suffixes.append("." + host)
        else:
            exact.add(host)
    return exact, tuple(suffixes)


class HostPolicy:
    def __init__(self, allowed: str | Iterable[str] | None = None, names: Iterable[str] | None = None):
        if allowed is not None and not isinstance(allowed, str):
            allowed = ",".join(allowed)
        self.exact, self.suffixes = parse_allowed(allowed)
        self.names = set(machine_names() if names is None else names)

    def allows(self, header: str | None) -> bool:
        host = split_host(header)
        if host is None:
            return False
        if is_ip_literal(host):
            return True
        if not _NAME_RE.match(host):
            return False
        if host == "localhost" or host.endswith(".localhost"):
            return True
        if host in self.names or host in self.exact:
            return True
        return any(host.endswith(suffix) for suffix in self.suffixes)

    def allows_switch(self, header: str | None) -> bool:
        """For the routes that switch a feature on which installs something (api_update.post_web, and those of Use
        GPU). Somebody on the same network may be able to answer for this machine's own host name, so that name
        does not count here: an IP address, localhost, or a name the owner has configured."""
        host = split_host(header)
        if host is None or not self.allows(header):
            return False
        return (is_ip_literal(host) or host == "localhost" or host.endswith(".localhost") or host in self.exact
                or any(host.endswith(suffix) for suffix in self.suffixes))

    def describe(self) -> str:
        extra = sorted(self.exact) + ["*" + s for s in self.suffixes]
        return "IP literals, localhost, " + ", ".join(sorted(self.names) + extra)


def make_middleware(policy: HostPolicy):
    @web.middleware
    async def host_middleware(request: web.Request, handler):
        header = request.headers.get("Host")
        if len(request.headers.getall("Host", ())) != 1 or not policy.allows(header):
            log.warning("refused request for Host %r from %s (%s %s)",
                        (header or "")[:120], request.remote, request.method, request.path[:120])
            return web.Response(
                status=421, content_type="text/plain",
                text=("CYBERTRON does not answer to this host name.\n"
                      "Open it by IP address or as localhost, or add the name to "
                      f"{ENV_VAR} in /etc/cybertron/cybertron.env and restart the service.\n"),
            )
        return await handler(request)

    return host_middleware
