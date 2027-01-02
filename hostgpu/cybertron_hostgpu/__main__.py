"""``python -I -m cybertron_hostgpu --home FOLDER --backend NAME``: the GPU service, started by the launcher."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from cybertron_common.hostgpu import BACKENDS

from .service import serve


def main() -> int:
    parser = argparse.ArgumentParser(prog="cybertron_hostgpu")
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--backend", choices=BACKENDS, required=True)
    options = parser.parse_args()
    if not options.home.is_absolute():
        parser.error("--home has to be absolute")
    os.umask(0o077)
    try:
        os.setsid()                         # a Ctrl-C in the terminal that started it is not for us
    except OSError:
        pass                                # it leads a group of its own already
    return serve(options.home.resolve(), options.backend)


if __name__ == "__main__":
    sys.exit(main())
