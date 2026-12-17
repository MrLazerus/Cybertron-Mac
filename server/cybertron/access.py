"""Who may connect: the network restriction that stands in for a login (SPEC 4.1).

With ``CYBERTRON_AUTH=none`` (the default) there is no password. What protects the UI is where it
can be reached from:

* ``CYBERTRON_BIND`` is a loopback address (WSL: Windows reaches it through localhost
  forwarding): only this machine can connect, nothing else to enforce;
* any other bind address: only loopback and the sources in ``CYBERTRON_ALLOW_FROM`` (comma
  separated IPs / CIDRs) may connect. ``gridctl firewall-sync`` enforces this in the kernel (nft
  table ``inet cybertron``, chain ``input``); this module enforces the same rule again inside the
  server, so a flushed or not-yet-loaded nft table does not leave the UI open.

In ``password`` mode the restriction only applies when ``CYBERTRON_ALLOW_FROM`` is set.

The rule here and in ``vm/gridctl`` (``ui_policy``) must stay the same.
"""

from __future__ import annotations

import ipaddress
import logging
import re
from typing import Iterable

from aiohttp import web

log = logging.getLogger("cybertron.access")

AUTH_ENV = "CYBERTRON_AUTH"
ALLOW_ENV = "CYBERTRON_ALLOW_FROM"
BIND_ENV = "CYBERTRON_BIND"
MODES = ("none", "password")
DEFAULT_BIND = "127.0.0.1"

_ENTRY_RE = re.compile(r"^[0-9A-Fa-f:.]{2,45}(/[0-9]{1,3})?$")


def parse_mode(value: str | None) -> str:
    """``CYBERTRON_AUTH`` -> "none" | "password". Unset or empty means "none". Anything else is an
    error on purpose: a typo must not silently switch the login off (or on)."""
    mode = (value or "").strip().strip("\"'").lower()
    if not mode:
        return "none"
    if mode not in MODES:
        raise ValueError(f"{AUTH_ENV} must be 'none' or 'password', not {value!r}")
    return mode


def parse_network(entry: str):
    """One allow-list entry -> ip_network. Strict: a plain address or a CIDR whose host bits are
    zero; no names, no zones, no ranges. Raises ValueError."""
    text = entry.strip()
    if not _ENTRY_RE.match(text):
        raise ValueError(f"not an IP address or CIDR: {entry!r}")
    return ipaddress.ip_network(text, strict=True)


def parse_allow_from(value: str | Iterable[str] | None) -> tuple[list, list[str]]:
    """``CYBERTRON_ALLOW_FROM`` -> (networks, invalid entries). Invalid entries allow nothing."""
    if value is None:
        raw: list[str] = []
    elif isinstance(value, str):
        raw = value.strip().strip("\"'").replace(";", ",").split(",")
    else:
        raw = list(value)
    seen: dict = {}
    bad: list[str] = []
    for item in raw:
        item = item.strip()
        if not item:
            continue
        try:
            net = parse_network(item)
        except ValueError:
            bad.append(item)
            continue
        seen.setdefault(net, None)
    v4 = ipaddress.collapse_addresses(n for n in seen if n.version == 4)
    v6 = ipaddress.collapse_addresses(n for n in seen if n.version == 6)
    return list(v4) + list(v6), bad


def _show(net) -> str:
    return str(net.network_address) if net.prefixlen == net.max_prefixlen else str(net)


def is_loopback_bind(bind: str | None) -> bool:
    text = (bind or "").strip().strip("[]").lower()
    if text == "localhost":
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


class AccessPolicy:
    def __init__(self, mode: str = "none", bind: str | None = None, allow_from: str | Iterable[str] | None = None):
        self.mode = mode
        self.bind = (bind or DEFAULT_BIND).strip()
        self.networks, self.invalid = parse_allow_from(allow_from)
        for item in self.invalid:
            log.warning("%s: ignoring invalid entry %r (it allows nothing)", ALLOW_ENV, item)
        self.loopback_only = is_loopback_bind(self.bind)
        # Same condition as gridctl's ui_policy(): restrict whenever there is no login, and in
        # password mode when the operator listed sources.
        self.restricted = (not self.loopback_only) and (mode == "none" or bool(self.networks) or bool(self.invalid))

    @property
    def allow_from(self) -> list[str]:
        return [_show(n) for n in self.networks]

    def allows(self, remote: str | None) -> bool:
        if not self.restricted:
            return True
        if not remote:
            return False
        try:
            addr = ipaddress.ip_address(remote.split("%", 1)[0])
        except ValueError:
            return False
        if addr.version == 6 and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        if addr.is_loopback:
            return True
        return any(addr.version == net.version and addr in net for net in self.networks)

    def public(self) -> dict:
        """Non-secret summary for /api/state and the settings screen."""
        return {"auth": self.mode, "bind": self.bind, "allow_from": self.allow_from}

    def describe(self) -> str:
        if self.loopback_only:
            return f"this machine only (bound to {self.bind})"
        if not self.restricted:
            return f"any address that can reach {self.bind} (no {ALLOW_ENV})"
        return "this machine" + "".join(", " + n for n in self.allow_from)


def make_middleware(policy: AccessPolicy):
    @web.middleware
    async def access_middleware(request: web.Request, handler):
        if not policy.allows(request.remote):
            log.warning("refused connection from %s (%s %s): not in %s",
                        request.remote, request.method, request.path[:120], ALLOW_ENV)
            return web.Response(
                status=403, content_type="text/plain",
                text=("CYBERTRON does not accept connections from this address.\n"
                      f"Add it to {ALLOW_ENV} in /etc/cybertron/cybertron.env, then run\n"
                      "  sudo /opt/cybertron/vm/gridctl firewall-sync && sudo systemctl restart cybertron\n"),
            )
        return await handler(request)

    return access_middleware
