"""Who listens on a loopback port the control server is about to talk to.

A model server on this machine (``http://127.0.0.1:11434/v1``: Ollama, forwarded from the Mac
or the Windows host) has no login. While it is down, a program could listen on the same port
and receive everything the server sends to the model: every conversation. systemd's
``SocketBindDeny=`` cannot prevent that here (Ubuntu 24.04's systemd is built without
BPF_FRAMEWORK, so the program units do not carry it). This check is what holds: before every request
to a URL on this machine (loopback, 0.0.0.0 or ::, one of its own addresses or a name for them;
any port: LM Studio, vLLM and llama.cpp servers have no login either), the owner of the listening
socket is looked up in ``/proc/net/tcp`` and ``/proc/net/tcp6``, and a listener that belongs to
a program account is refused. What it cannot close: a program that binds the port in the instant between
this check and the connection, and a program with sudo (root can do anything in the VM).
"""

from __future__ import annotations

import grp
import ipaddress
import pwd
import socket
from urllib.parse import urlsplit

from cybertron_common import paths

PROC_FILES = ("/proc/net/tcp", "/proc/net/tcp6")
HOSTS_FILE = "/etc/hosts"
LISTEN = "0A"


def listener_uids(port: int, files=PROC_FILES) -> set[int]:
    """Uids owning a listening TCP socket (any address) on ``port``. Empty without /proc."""
    uids: set[int] = set()
    for path in files:
        try:
            with open(path, "r", encoding="ascii", errors="replace") as handle:
                lines = handle.read(4 * 1024 * 1024).splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 8 or fields[3] != LISTEN or ":" not in fields[1]:
                continue
            try:
                if int(fields[1].rsplit(":", 1)[1], 16) == port:
                    uids.add(int(fields[7]))
            except ValueError:
                continue
    return uids


def is_program_uid(uid: int) -> bool:
    try:
        name = pwd.getpwuid(uid).pw_name
    except KeyError:
        return False
    if not name.startswith(paths.PROGRAM_USER_PREFIX):
        return False
    try:
        return name in grp.getgrnam(paths.PROGRAMS_GROUP).gr_mem
    except KeyError:
        return True                     # no program group: a "program-" name is reason enough to refuse


def _parse_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """``host`` as an address, also in the short forms the resolver accepts (``127.1``,
    ``0x7f.1``, ``2130706433``)."""
    try:
        return ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        pass
    if host and all(c in "0123456789abcdefx." for c in host) and any(c.isdigit() for c in host):
        try:
            return ipaddress.IPv4Address(socket.inet_aton(host))
        except (OSError, ValueError):
            return None
    return None


def is_own_address(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True when ``ip`` is an address of this machine (a socket can be bound to it)."""
    family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as probe:
            probe.bind((str(ip), 0))
        return True
    except OSError:
        return False


def _hosts_addresses(name: str, path: str = HOSTS_FILE) -> list[str]:
    """Addresses ``/etc/hosts`` gives for ``name`` (no DNS: this runs before every request)."""
    out: list[str] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            lines = handle.read(256 * 1024).splitlines()
    except OSError:
        return out
    for line in lines:
        fields = line.split("#", 1)[0].split()
        if len(fields) >= 2 and name in (f.lower().rstrip(".") for f in fields[1:]):
            out.append(fields[0])
    return out


def _is_local_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    # 0.0.0.0 and :: reach this machine on Linux, as does any of its own addresses.
    return ip.is_loopback or ip.is_unspecified or is_own_address(ip)


def loopback_port(url: str, hosts_file: str = HOSTS_FILE) -> int | None:
    """The port of ``url`` when its host is this machine (loopback, 0.0.0.0 or ::, one of its own
    addresses, its host name or a name /etc/hosts maps to one of those), else None."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError:
        return None
    if not host:
        return None
    if host == "localhost" or host.endswith(".localhost"):
        return port
    ip = _parse_ip(host)
    if ip is not None:
        return port if _is_local_ip(ip) else None
    try:
        if host == socket.gethostname().lower().rstrip("."):
            return port
    except OSError:
        pass
    for text in _hosts_addresses(host, hosts_file):
        found = _parse_ip(text)
        if found is not None and _is_local_ip(found):
            return port
    return None


def squatter_error(url: str, files=PROC_FILES) -> str | None:
    """An error text when a program account listens on the loopback port of ``url``."""
    port = loopback_port(url)
    if port is None:
        return None
    owners = sorted(u for u in listener_uids(port, files) if is_program_uid(u))
    if not owners:
        return None
    names = []
    for uid in owners:
        try:
            names.append(pwd.getpwuid(uid).pw_name)
        except KeyError:
            names.append(str(uid))
    return ("Refusing to send the request: port %d on this machine is held by the program account %s, "
            "not by the model server. Stop that program's desktop to free the port, start the model server "
            "and try again." % (port, ", ".join(names)))
