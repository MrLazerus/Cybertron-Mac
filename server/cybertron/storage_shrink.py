"""Gives the empty space in the database back to the disk, in a process of its own (SPEC 4.6, "Storage").

    python3 -I storage_shrink.py <database> steps|full|finish <temp folder> <seconds> <bytes to leave free>

Started by storage.py, never by hand. Standard library only. It can be killed at any moment: SQLite keeps the
database whole. Each line it prints is one JSON object; the last one has "end".

* steps:  frees the empty pages a few at a time. Needs a file that is in incremental mode already.
* full:   one VACUUM, which also puts the file into incremental mode. Holds the write lock while it copies.
* finish: copies the write-ahead file back into the database, and empties it. Blocks nobody.

It never closes its connection the normal way: if the server has gone, this connection is the last one, and
closing it would copy the whole write-ahead file back under a lock. It ends with os._exit instead.
"""

from __future__ import annotations

import json
import os
import select
import sqlite3
import sys
import threading
import time
from urllib.parse import quote

STEP_PAGES = 2000
WAL_LIMIT = 32 * 1024 * 1024        # steps stop here: a reader is in the way, and the file would only grow
JOURNAL_LIMIT = 32 * 1024 * 1024
PAUSE = 0.02                        # between two steps, so that the server gets its turn
LOOK = 0.25
MODES = ("steps", "full", "finish")


def say(**line: object) -> None:
    try:
        os.write(1, (json.dumps(line) + "\n").encode("utf-8"))
    except OSError:                 # the server has gone
        os._exit(1)


def leave(end: str, **more: object) -> None:
    say(end=end, **more)
    os._exit(0)


def wal_size(path: str) -> int:
    try:
        return os.stat(path + "-wal").st_size
    except OSError:
        return 0


def temp_folder(path: str) -> None:
    """Before SQLite is used for the first time: later it does not look at the variable any more. Without this
    check it would quietly take another folder, which may be too small, or in memory."""
    os.makedirs(path, mode=0o700, exist_ok=True)
    probe = os.path.join(path, "probe-%d" % os.getpid())
    with open(probe, "wb") as handle:
        handle.write(b"x")
    os.unlink(probe)
    os.environ["SQLITE_TMPDIR"] = path


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect("file:%s?mode=rw" % quote(path), uri=True, isolation_level=None, check_same_thread=False, timeout=10)
    if hasattr(conn, "setconfig"):      # Python 3.12
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    # Every setting that matters is made here: what SQLite was built with differs from system to system.
    for pragma in ("synchronous=NORMAL", "journal_size_limit=%d" % JOURNAL_LIMIT, "wal_autocheckpoint=0", "temp_store=FILE"):
        conn.execute("PRAGMA " + pragma).fetchall()
    return conn


def number(conn: sqlite3.Connection, pragma: str) -> int:
    return int(conn.execute("PRAGMA " + pragma).fetchone()[0])


def copy_back(conn: sqlite3.Connection, kind: str = "PASSIVE") -> tuple:
    """(busy, frames in the write-ahead file, frames copied). Never waits for a lock."""
    conn.execute("PRAGMA busy_timeout=0").fetchall()
    try:
        return tuple(conn.execute("PRAGMA wal_checkpoint(%s)" % kind).fetchone())
    except sqlite3.OperationalError:
        return 1, -1, -1
    finally:
        conn.execute("PRAGMA busy_timeout=10000").fetchall()


def finish(conn: sqlite3.Connection, tries: int = 8, pause: float = 0.5) -> str:
    """PASSIVE first, until everything is copied: it takes no lock that a writer needs. A TRUNCATE that still
    has something to copy would do that while every write of the server waits."""
    copied = False
    for attempt in range(tries):
        before = -1
        while True:
            busy, frames, done = copy_back(conn)
            copied = not busy and frames == done
            if copied or done <= before:
                break
            before = done
        if copied and not copy_back(conn, "TRUNCATE")[0]:
            return "done"
        time.sleep(pause)
    return "copied" if copied else "reader"


def steps(conn: sqlite3.Connection, path: str) -> str:
    free = total = number(conn, "freelist_count")
    if number(conn, "auto_vacuum") != 2:
        return "not_converted"
    say(phase="steps", done=0, total=total)
    while free:
        for _ in conn.execute("PRAGMA incremental_vacuum(%d)" % STEP_PAGES):      # one row for each page
            pass
        copy_back(conn)
        left = number(conn, "freelist_count")
        say(phase="steps", done=max(total - left, 0), total=total)
        if left >= free:
            break
        free = left
        if wal_size(path) > WAL_LIMIT:
            return "reader"
        time.sleep(PAUSE)
    finish(conn, tries=2, pause=0.1)
    return "done"


def full(conn: sqlite3.Connection) -> str:
    say(phase="copying")
    conn.execute("PRAGMA auto_vacuum=INCREMENTAL").fetchall()
    conn.execute("VACUUM")
    return "committed"


def work(mode: str, path: str, answer: list) -> None:
    try:
        conn = connect(path)
        answer.append(conn)         # keeps it open: see above
        if mode == "steps":
            leave(steps(conn, path))
        elif mode == "full":
            leave(full(conn))
        else:
            say(phase="finishing")
            leave(finish(conn))
    except sqlite3.Error as exc:
        text = str(exc)
        leave("space" if "disk is full" in text or "disk I/O" in text else "error", detail=text[:300])
    except BaseException as exc:    # the main thread must not wait for a thread that has ended
        leave("error", detail="%s: %s" % (type(exc).__name__, exc))


def free_bytes(folder: str) -> int:
    stat = os.statvfs(folder)
    return stat.f_bavail * stat.f_frsize


def main(argv: list) -> None:
    if len(argv) != 6 or argv[2] not in MODES:
        sys.exit("usage: storage_shrink.py <database> steps|full|finish <temp folder> <seconds> <bytes to leave free>")
    path, mode, folder = argv[1:4]
    until, least = time.monotonic() + float(argv[4]), int(argv[5])
    try:
        temp_folder(folder)
    except OSError as exc:
        leave("error", detail="the folder for temporary files cannot be used: %s" % exc)
    threading.Thread(target=work, args=(mode, path, []), daemon=True).start()
    looked = 0.0
    while True:
        now = time.monotonic()
        if now >= until:
            leave("time")
        if mode != "finish" and now - looked >= 1:      # finishing needs no space: it is what frees some
            looked = now
            if free_bytes(folder) < least:
                leave("space")
        # The other end of stdin is the server. It never writes; when it has gone, this can be read to its end.
        if select.select([0], [], [], LOOK)[0] and not os.read(0, 1024):
            os._exit(1)


if __name__ == "__main__":
    main(sys.argv)
