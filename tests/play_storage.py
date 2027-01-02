#!/usr/bin/env python3
"""A grid to click through Settings > Storage in a browser, without a VM.

    .venv/bin/python tests/play_storage.py [--port 7719] [--converted] [--megabytes 300]

A real server with simulated programs, on a data file in a temporary folder as an older version would have left it:
old and new messages, pictures and tool steps of three programs, and empty space. --converted starts with a file
that is tidied in small steps. The folder is removed at the end. A tool for the development; nothing installs it.
"""
from __future__ import annotations

import argparse
import shutil
import struct
import sys
import tempfile
import zlib
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
for part in ("common", "server", "programd", "scripts", "tests"):
    sys.path.insert(0, str(REPO / part))

from aiohttp import web  # noqa: E402
from cybertron.app import create_app  # noqa: E402
from storage_support import MB, Filler, card, old_kind_of_file  # noqa: E402


def picture(red: int, size: int) -> bytes:
    """A PNG of one colour; what follows its end only makes it large."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = (b"\0" + bytes((red, 90, 160)) * 320) * 200
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 320, 200, 8, 2, 0, 0, 0)) \
        + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"") + b"\0" * size


def fill(db, megabytes: int) -> None:
    fill = Filler(db)
    with db.tx():
        for index, name in enumerate(("Ada", "Ben", "Cy with a rather long name")):
            program = fill.program(name.replace(" ", "-"))
            db.x("UPDATE programs SET name=? WHERE id=?", (name, program))
            for number in range(120):
                days = 400 - number * 3.3
                fill.message(program, days, "Please look at number %d." % number)
                fill.card(program, days, 20_000 * (3 - index), run=number, args={"command": "ls -l /home | sort # %d" % number})
                if number % 6 == 0:
                    fill.card(program, days, 300, picture(number * 2, 300_000), run=number, name="screenshot", has_image=True)
                if number % 40 == 0:
                    mid = fill.message(program, days, "What is this?")
                    data = picture(200, 900_000)
                    db.x("INSERT INTO message_images(message_id, program_id, position, mime, name, size, data, created_at) SELECT "
                         "id, program_id, 0, 'image/png', 'photo.png', ?, ?, created_at FROM messages WHERE id=?", (len(data), data, mid))
    fill.empty_space(megabytes)


def main() -> None:
    parser = argparse.ArgumentParser(description="A grid for clicking through Settings > Storage.")
    parser.add_argument("--port", type=int, default=7719)
    parser.add_argument("--converted", action="store_true")
    parser.add_argument("--megabytes", type=int, default=300, help="of empty space (%d bytes each)" % MB)
    args = parser.parse_args()
    folder = Path(tempfile.mkdtemp(prefix="cybertron-play-storage-"))
    try:
        (folder / "data").mkdir()
        (folder / "token").write_text("not-used\n")
        if not args.converted:
            old_kind_of_file(folder / "data" / "grid.db")
        app = create_app(data_dir=folder / "data", web_dir=REPO / "web", novnc_dir=folder, fake=True,
                         setup_token_file=folder / "token", auth_mode="none")
        fill(app["ctx"].db, args.megabytes)
        print("http://127.0.0.1:%d/#/settings/storage" % args.port, flush=True)
        web.run_app(app, host="127.0.0.1", port=args.port, print=None)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


if __name__ == "__main__":
    main()
