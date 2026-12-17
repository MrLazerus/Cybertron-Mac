"""``python3 -m cybertron`` — run the control server.

Environment:
  CYBERTRON_BIND   address to listen on           (default 127.0.0.1; provision: 127.0.0.1 on WSL, else 0.0.0.0)
                  127.0.0.1 also listens on [::1], so that nothing else can answer "localhost"
  CYBERTRON_PORT   TCP port                       (default 7717)
  CYBERTRON_DATA   data directory                 (default /var/lib/cybertron)
  CYBERTRON_WEB    web UI directory               (default: web/ next to the server code)
  CYBERTRON_NOVNC  noVNC directory                (default /usr/share/novnc)
  CYBERTRON_FAKE   1 = simulate gridctl and programd  (development without a VM)
  CYBERTRON_LOG    log level                      (default INFO)
  CYBERTRON_ALLOWED_HOSTS  extra Host names the server answers to, comma separated (reverse proxy
                  or DNS name; ".example.com" = any sub-domain). IP literals, localhost and the
                  machine's own host name are always accepted; other names get 421 (hostcheck.py)
  CYBERTRON_AUTH   "none" (default) = no login: the UI opens straight into the grid and is
                  protected by where it can be reached from; "password" = admin password
  CYBERTRON_ALLOW_FROM     comma separated IPs/CIDRs that may connect besides this machine when
                  the bind address is not loopback (access.py; gridctl firewall-sync enforces
                  the same list in nft). Always applied without a login.
  CYBERTRON_SESSION_KEY    password mode only: "required" = every session is bound to a session
                  key (auth.py); default: only for clients that ask for one at login
"""

from __future__ import annotations

import argparse
import errno
import logging
import os
import socket
import sys

from aiohttp import web

from . import __version__
from .app import create_app


def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError:
        raise SystemExit(f"cybertron: invalid port {value!r}")
    if not 1 <= port <= 65535:
        raise SystemExit(f"cybertron: invalid port {value!r}")
    return port


def listen_hosts(bind: str, port: int) -> list[str]:
    """Addresses to listen on for ``bind``. ``127.0.0.1`` also takes ``::1`` when it can.

    "localhost" means both loopback addresses, and browsers (and the WSL localhost relay) may try
    ``::1`` first. A port that is only taken on 127.0.0.1 can be opened on ``[::1]`` by any local
    user, a program included, and a page served from there IS ``http://localhost:<port>`` as far as
    the browser is concerned: the same origin as the real UI, which no Origin check can tell
    apart. Holding both addresses closes that. Other bind addresses are used as given."""
    if bind.strip() != "127.0.0.1" or not socket.has_ipv6:
        return [bind]
    log = logging.getLogger("cybertron")
    try:
        probe = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    except OSError:
        return [bind]
    try:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("::1", port))
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            log.error("another process is already listening on [::1]:%d. CYBERTRON only answers on "
                      "127.0.0.1:%d; open the UI as http://127.0.0.1:%d/, not as localhost, and find "
                      "out what that process is (ss -ltnp)", port, port, port)
        return [bind]                    # no IPv6 loopback on this machine
    finally:
        probe.close()
    return [bind, "::1"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cybertron", description="CYBERTRON control server")
    parser.add_argument("--bind", default=os.environ.get("CYBERTRON_BIND") or "127.0.0.1")
    parser.add_argument("--port", default=os.environ.get("CYBERTRON_PORT") or "7717")
    parser.add_argument("--version", action="version", version=f"cybertron {__version__}")
    args = parser.parse_args(argv)
    port = _port(str(args.port))

    level = getattr(logging, (os.environ.get("CYBERTRON_LOG") or "INFO").upper(), logging.INFO)
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)

    try:
        app = create_app(bind=args.bind)
    except Exception as exc:
        logging.getLogger("cybertron").exception("startup failed")
        print(f"cybertron: startup failed: {exc}", file=sys.stderr)
        return 1
    hosts = listen_hosts(args.bind, port)
    logging.getLogger("cybertron").info(
        "listening on %s", ", ".join("http://%s:%d" % (f"[{h}]" if ":" in h else h, port) for h in hosts))
    # run_app handles SIGINT/SIGTERM: on_shutdown closes SSE/VNC streams, on_cleanup closes the
    # runtime (stopping runs) and the database.
    web.run_app(app, host=hosts if len(hosts) > 1 else hosts[0], port=port, access_log=None, shutdown_timeout=5.0, print=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
