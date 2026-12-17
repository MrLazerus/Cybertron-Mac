"""python3 -m cybertron_programd --slug <slug>"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys

from .config import load_config
from .server import serve


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cybertron_programd", description="CYBERTRON per-program tool daemon")
    parser.add_argument("--slug", required=True, help="program slug (the Linux user is program-<slug>)")
    parser.add_argument("--socket", default=None, help="unix socket path (default /run/cybertron/<slug>/programd.sock)")
    parser.add_argument("--home", default=None, help="program home directory (default: this user's home)")
    parser.add_argument("--verbose", action="store_true")
    ns = parser.parse_args(argv)

    logging.basicConfig(level=logging.DEBUG if ns.verbose else logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        cfg = load_config(ns.slug, home=ns.home, socket_path=ns.socket)
    except ValueError as exc:
        print(f"cybertron_programd: {exc}", file=sys.stderr)
        return 2

    async def run() -> None:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        await serve(cfg, stop)

    try:
        asyncio.run(run())
    except OSError as exc:
        print(f"cybertron_programd: cannot start: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
