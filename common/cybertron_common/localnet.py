"""Local network access of a program (SPEC Deviations "Local network").

Programs never reach the home or office network: the firewall (``gridctl``) rejects every
destination in ``BLOCKED_V4`` / ``BLOCKED_V6`` for program accounts, except the VM's own addresses
and the DNS servers the VM itself uses. A program's "Local network access" list lets it reach
chosen addresses again. One entry:

    192.168.1.20          one address, every port
    192.168.1.0/24        a network, every port
    192.168.1.20:8080     one address, one port (TCP and UDP)
    192.168.1.0/24:631    a network, one port
    fd00::5   fd00::/64   [fd00::5]:8080   [fd00::/64]:8080

Strict on purpose: no host names, no ranges, no host bits in a network, and an entry must lie
inside one of the blocked ranges (anything else is reachable anyway, or is the VM itself) and
be no wider than a /8 (IPv4) or /32 (IPv6), so a catch-all cannot be written. The port of the
control server and the local model port (11434) are refused: programs never reach them, and the
firewall rejects them before this list is consulted anyway.

The same rules live in ``vm/gridctl`` (``parse_localnet_entry``), which runs as root and imports
nothing from here; tests/test_localnet.py keeps the two in step.
"""

from __future__ import annotations

import ipaddress
import re

MAX_ENTRIES = 16
MIN_PREFIX_V4 = 8
MIN_PREFIX_V6 = 32
LOCAL_LLM_PORT = 11434

# Destinations a program never reaches unless its list says so.
BLOCKED_V4 = ("0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "169.254.0.0/16", "172.16.0.0/12",
              "192.168.0.0/16", "224.0.0.0/4", "240.0.0.0/4")
BLOCKED_V6 = ("fc00::/7", "fe80::/10", "ff00::/8",
              # NAT64 (RFC 6052 well-known prefix) to the blocked IPv4 ranges and loopback, and
              # the local-use NAT64 prefix (RFC 8215): a translator on the LAN would otherwise
              # carry a program to 64:ff9b::192.168.1.1 = 192.168.1.1.
              "64:ff9b::/104", "64:ff9b::a00:0/104", "64:ff9b::6440:0/106", "64:ff9b::7f00:0/104",
              "64:ff9b::a9fe:0/112", "64:ff9b::ac10:0/108", "64:ff9b::c0a8:0/112", "64:ff9b::e000:0/100",
              "64:ff9b::f000:0/100", "64:ff9b:1::/48")
# Blocked, but never allowed through the list: "this network" (0.0.0.0 is the VM itself).
NEVER_ALLOWED = ("0.0.0.0/8",)

_ENTRY_RE = re.compile(
    r"(?P<v4>[0-9]{1,3}(?:\.[0-9]{1,3}){3}(?:/[0-9]{1,2})?)(?::(?P<p4>[0-9]{1,5}))?"
    r"|\[(?P<b6>[0-9A-Fa-f:.]{2,45}(?:/[0-9]{1,3})?)\](?::(?P<p6>[0-9]{1,5}))?"
    r"|(?P<v6>[0-9A-Fa-f:.]{2,45}(?:/[0-9]{1,3})?)")

_BLOCKED = [ipaddress.ip_network(n) for n in BLOCKED_V4 + BLOCKED_V6]
_NEVER = [ipaddress.ip_network(n) for n in NEVER_ALLOWED]


class LocalNetError(ValueError):
    """An entry or a list that may not be stored. The message is meant for the user."""


def parse_entry(text: str, reserved_ports: tuple[int, ...] = ()) -> tuple:
    """One entry → ``(ip_network, port or None)``. Raises LocalNetError."""
    raw = text.strip() if isinstance(text, str) else ""
    match = _ENTRY_RE.fullmatch(raw)
    if not raw or not match:
        raise LocalNetError("%r is not an address, a network or address:port" % (raw or text))
    net_text = match.group("v4") or match.group("b6") or match.group("v6")
    port_text = match.group("p4") or match.group("p6")
    if match.group("v6") and net_text.count(":") < 2:
        raise LocalNetError("%r is not an address, a network or address:port" % raw)
    try:
        net = ipaddress.ip_network(net_text, strict=True)
    except ValueError as exc:
        if "host bits" in str(exc):
            loose = ipaddress.ip_network(net_text, strict=False)
            raise LocalNetError("%s has host bits set; the network is %s" % (net_text, loose))
        raise LocalNetError("%r is not a valid IP address or network" % net_text)
    if match.group("v4") and net.version != 4 or (match.group("b6") or match.group("v6")) and net.version != 6:
        raise LocalNetError("%r is not a valid IP address or network" % raw)
    if any(net.subnet_of(n) for n in _NEVER if n.version == net.version):
        raise LocalNetError("%s is this machine itself, not a device on the network" % net)
    if not any(net.version == n.version and net.subnet_of(n) for n in _BLOCKED):
        if net.is_loopback:
            raise LocalNetError("%s is this machine's loopback; programs reach it already" % net)
        raise LocalNetError("%s is not a local network address (programs reach public addresses "
                            "whenever Internet access is on)" % net)
    minimum = MIN_PREFIX_V4 if net.version == 4 else MIN_PREFIX_V6
    if net.prefixlen < minimum:
        raise LocalNetError("%s is too wide: at most a /%d may be allowed" % (net, minimum))
    port = None
    if port_text is not None:
        port = int(port_text)
        if not 1 <= port <= 65535 or port_text != str(port):
            raise LocalNetError("%r: the port must be a number from 1 to 65535" % raw)
        if port == LOCAL_LLM_PORT:
            raise LocalNetError("port %d is the local model port; programs never reach it" % port)
        if port in reserved_ports:
            raise LocalNetError("port %d is the port of Cybertron itself; programs never reach it" % port)
    return net, port


def entry_text(net, port) -> str:
    """Canonical text of an entry (what is stored and shown)."""
    base = str(net.network_address) if net.prefixlen == net.max_prefixlen else str(net)
    if port is None:
        return base
    return ("[%s]:%d" if net.version == 6 else "%s:%d") % (base, port)


def clean_list(value, reserved_ports: tuple[int, ...] = ()) -> list[str]:
    """A list of entries as given by the API (list of strings, or one string with commas or
    new lines) → canonical, de-duplicated, in the given order. Raises LocalNetError."""
    if value is None:
        return []
    if isinstance(value, str):
        items = [part for part in re.split(r"[\s,]+", value) if part]
    elif isinstance(value, list):
        items = value
    else:
        raise LocalNetError("the local network list must be a list of addresses")
    out: list[str] = []
    for item in items:
        if not isinstance(item, str):
            raise LocalNetError("each local network entry must be text")
        text = entry_text(*parse_entry(item, reserved_ports))
        if text not in out:
            out.append(text)
    if len(out) > MAX_ENTRIES:
        raise LocalNetError("at most %d local network entries are allowed" % MAX_ENTRIES)
    return out
