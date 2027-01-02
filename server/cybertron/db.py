"""SQLite access layer (SPEC 4.5).

One connection in WAL mode shared by the whole process. Calls are short and synchronous, so the
asyncio code calls them directly; a re-entrant lock keeps the connection safe if something does
use it from a worker thread.

    db.q(sql, params)   -> list[dict]
    db.one(sql, params) -> dict | None
    db.x(sql, params)   -> lastrowid for INSERT/REPLACE, otherwise rowcount
    with db.tx(): ...   -> atomic block (nestable; rolls back on exception)

Never ``await`` inside a ``tx()`` block.

Secrets are stored encrypted (vault.py). ``q`` and ``one`` return them decrypted when their key is there;
``raw`` is ``q`` without that.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

from . import code_store

SCHEMA_VERSION = 1

# The write-ahead file (grid.db-wal). When it is larger than WAL_LARGE, copying it back is work for a process of
# its own (storage.py), not for a write of the server, nor for its stop. vm/gridctl uses the same number.
WAL_LARGE = 64 * 1024 * 1024
WAL_LIMIT = 32 * 1024 * 1024        # the next write cuts it to this, once all of it has been copied back
AUTOCHECKPOINT = 1000               # SQLite's own default, in pages

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, created_at TEXT, expires_at TEXT, key_hash TEXT);
CREATE TABLE IF NOT EXISTS providers(id INTEGER PRIMARY KEY, name TEXT, base_url TEXT, api_key TEXT, model TEXT,
          headers TEXT, verify_tls INTEGER, vision INTEGER, context_tokens INTEGER, max_output_tokens INTEGER,
          temperature REAL, extra_body TEXT, is_default INTEGER, protocol TEXT DEFAULT 'openai');
CREATE TABLE IF NOT EXISTS programs(id INTEGER PRIMARY KEY, slug TEXT UNIQUE, name TEXT, role TEXT, color TEXT,
     provider_id INTEGER, model TEXT, approval_mode TEXT, allowed_tools TEXT, allow_sudo INTEGER,
     allow_internet INTEGER, max_steps INTEGER, display INTEGER UNIQUE, paused INTEGER, created_at TEXT,
     last_activity_at TEXT, brain_review TEXT DEFAULT 'off', position INTEGER, avatar_version TEXT,
     local_network TEXT, host_gpu_tools INTEGER, outside_cards INTEGER);
CREATE TABLE IF NOT EXISTS program_avatars(program_id INTEGER PRIMARY KEY, mime TEXT, data BLOB, version TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, program_id INTEGER, run_id INTEGER, role TEXT, kind TEXT,
         content TEXT, reasoning TEXT, tool TEXT, source TEXT, image BLOB, created_at TEXT);
CREATE TABLE IF NOT EXISTS message_images(id INTEGER PRIMARY KEY AUTOINCREMENT, message_id INTEGER, program_id INTEGER,
         position INTEGER, mime TEXT, name TEXT, path TEXT, size INTEGER, width INTEGER, height INTEGER,
         data BLOB, created_at TEXT);
CREATE TABLE IF NOT EXISTS history(id INTEGER PRIMARY KEY, program_id INTEGER, run_id INTEGER, msg TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS runs(id INTEGER PRIMARY KEY, program_id INTEGER, source TEXT, status TEXT, steps INTEGER,
     started_at TEXT, ended_at TEXT, error TEXT, prompt_tokens INTEGER, completion_tokens INTEGER);
CREATE TABLE IF NOT EXISTS approvals(id INTEGER PRIMARY KEY, program_id INTEGER, message_id INTEGER, tool TEXT,
     args TEXT, status TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS brain_meta(program_id INTEGER, name TEXT, mode TEXT, enabled INTEGER,
     PRIMARY KEY(program_id, name));
CREATE TABLE IF NOT EXISTS resources(id INTEGER PRIMARY KEY, program_id INTEGER, name TEXT, kind TEXT, location TEXT,
     notes TEXT, env TEXT, mcp TEXT, mcp_state TEXT, delivery TEXT);
CREATE TABLE IF NOT EXISTS routines(id INTEGER PRIMARY KEY, program_id INTEGER, name TEXT, schedule TEXT, prompt TEXT,
     enabled INTEGER, last_run_at TEXT, next_run_at TEXT, last_status TEXT);
CREATE TABLE IF NOT EXISTS pending_inputs(message_id INTEGER PRIMARY KEY, program_id INTEGER, source TEXT,
     routine_id INTEGER, text TEXT, llm_text TEXT);
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, at TEXT, actor TEXT, action TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS shared_audience(kind TEXT, ref TEXT, program_ids TEXT, PRIMARY KEY(kind, ref));
CREATE TABLE IF NOT EXISTS team_programs(program_id INTEGER PRIMARY KEY, slug TEXT, created_at TEXT, own_paused INTEGER,
     hold TEXT);
CREATE TABLE IF NOT EXISTS team_units(id INTEGER PRIMARY KEY AUTOINCREMENT, parent_id INTEGER, name TEXT, purpose TEXT,
     manager_id INTEGER, template TEXT, paused INTEGER DEFAULT 0, position INTEGER, created_at TEXT);
CREATE TABLE IF NOT EXISTS team_members(unit_id INTEGER, program_id INTEGER, PRIMARY KEY(unit_id, program_id));
CREATE TABLE IF NOT EXISTS team_rules(id INTEGER PRIMARY KEY AUTOINCREMENT, effect TEXT, from_kind TEXT, from_id INTEGER,
     to_kind TEXT, to_id INTEGER, kinds TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS team_reach(low_id INTEGER, high_id INTEGER, fingerprint TEXT, confirmed_at TEXT,
     PRIMARY KEY(low_id, high_id));
CREATE TABLE IF NOT EXISTS team_links(low_id INTEGER, high_id INTEGER, providers TEXT, noted_at TEXT,
     PRIMARY KEY(low_id, high_id));
CREATE TABLE IF NOT EXISTS team_chains(id INTEGER PRIMARY KEY AUTOINCREMENT, started_by TEXT, program_id INTEGER,
     program_name TEXT, state TEXT, reason TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS team_runs(id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER, kind TEXT, started_by TEXT,
     chain_id INTEGER, program_id INTEGER, program_name TEXT, level TEXT, hop INTEGER, charged_to INTEGER,
     model_calls INTEGER DEFAULT 0, named TEXT, user_wrote INTEGER DEFAULT 0, outcome TEXT, created_at TEXT,
     started_at TEXT, ended_at TEXT);
CREATE TABLE IF NOT EXISTS team_messages(id INTEGER PRIMARY KEY AUTOINCREMENT, chain_id INTEGER, hop INTEGER, level TEXT,
     reply_level TEXT, kind TEXT, from_id INTEGER, from_slug TEXT, from_name TEXT, from_model TEXT, from_run INTEGER,
     to_id INTEGER, to_slug TEXT, to_name TEXT, to_model TEXT, reply_to INTEGER, subject TEXT, body TEXT, via TEXT,
     state TEXT, reason TEXT, quiet INTEGER DEFAULT 0, attempts INTEGER DEFAULT 0, failures INTEGER DEFAULT 0,
     sent_no INTEGER, opened_no INTEGER, created_at TEXT, opened_at TEXT, ended_at TEXT);
CREATE TABLE IF NOT EXISTS team_opened(team_run_id INTEGER, message_id INTEGER, PRIMARY KEY(team_run_id, message_id));
CREATE TABLE IF NOT EXISTS team_exposure(program_id INTEGER, origin_id INTEGER, since TEXT,
     PRIMARY KEY(program_id, origin_id));
CREATE TABLE IF NOT EXISTS team_passes(low_id INTEGER, high_id INTEGER, carrier_id INTEGER, fingerprint TEXT, given_at TEXT,
     PRIMARY KEY(low_id, high_id, carrier_id));
CREATE TABLE IF NOT EXISTS team_known(program_id INTEGER PRIMARY KEY, slug TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS team_escalations(id INTEGER PRIMARY KEY AUTOINCREMENT, program_id INTEGER, program_name TEXT,
     program_created TEXT, team_run_id INTEGER, chain_id INTEGER, level TEXT, hop INTEGER, requests TEXT, subject TEXT,
     body TEXT, origins TEXT, state TEXT, reason TEXT, answer TEXT, allow_work INTEGER DEFAULT 0, answer_run INTEGER,
     told_by INTEGER, sent_no INTEGER, created_at TEXT, answered_at TEXT, ended_at TEXT);
CREATE TABLE IF NOT EXISTS gpu_jobs(job TEXT PRIMARY KEY, program_slug TEXT, program_created TEXT, program_name TEXT, tool TEXT,
     name TEXT, model TEXT, state TEXT, approval TEXT, digest TEXT, detail TEXT, created_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS gpu_unit_budgets(unit_id INTEGER PRIMARY KEY, hours_per_week REAL, updated_at TEXT);
CREATE TABLE IF NOT EXISTS gpu_unit_hours(approval TEXT PRIMARY KEY, unit_id INTEGER, tool TEXT, state TEXT, estimate REAL,
     used REAL, unsure REAL, looked_at TEXT, created_at TEXT, ended_at TEXT);
CREATE TABLE IF NOT EXISTS team_template_edits(path TEXT PRIMARY KEY, content TEXT, base_sha TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS team_template_teams(id INTEGER PRIMARY KEY AUTOINCREMENT, template TEXT, variant TEXT,
     version INTEGER, name TEXT, unit_id INTEGER, state TEXT, detail TEXT, plan TEXT, created_at TEXT, ended_at TEXT);
CREATE TABLE IF NOT EXISTS team_template_programs(program_id INTEGER PRIMARY KEY, slug TEXT, created_at TEXT, team_id INTEGER,
     template TEXT, variant TEXT, role TEXT, lead INTEGER);
CREATE TABLE IF NOT EXISTS team_template_files(program_id INTEGER, name TEXT, source TEXT, sha TEXT,
     PRIMARY KEY(program_id, name));

CREATE INDEX IF NOT EXISTS idx_messages_program ON messages(program_id, id);
CREATE INDEX IF NOT EXISTS idx_message_images_msg ON message_images(message_id, id);
CREATE INDEX IF NOT EXISTS idx_message_images_program ON message_images(program_id, id);
CREATE INDEX IF NOT EXISTS idx_history_program ON history(program_id, id);
CREATE INDEX IF NOT EXISTS idx_runs_program ON runs(program_id, id);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status, id);
CREATE INDEX IF NOT EXISTS idx_resources_program ON resources(program_id, id);
CREATE INDEX IF NOT EXISTS idx_routines_program ON routines(program_id, id);
CREATE INDEX IF NOT EXISTS idx_team_messages_chain ON team_messages(chain_id, id);
CREATE INDEX IF NOT EXISTS idx_team_messages_to ON team_messages(to_id, state);
CREATE INDEX IF NOT EXISTS idx_team_messages_from ON team_messages(from_id, created_at);
CREATE INDEX IF NOT EXISTS idx_team_messages_state ON team_messages(state, kind);
CREATE INDEX IF NOT EXISTS idx_team_messages_reply ON team_messages(reply_to);
CREATE INDEX IF NOT EXISTS idx_team_runs_outcome ON team_runs(outcome, created_at);
CREATE INDEX IF NOT EXISTS idx_team_chains_state ON team_chains(state, id);
CREATE INDEX IF NOT EXISTS idx_team_escalations_state ON team_escalations(state, program_id);
"""


class _Raw:
    """q/x over the bare connection, for repairs that run before ``Database`` is ready."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    def q(self, sql: str, params: Sequence[Any] = ()) -> list[dict]:
        return [dict(r) for r in self._conn.execute(sql, tuple(params)).fetchall()]

    def x(self, sql: str, params: Sequence[Any] = ()) -> int:
        return int(self._conn.execute(sql, tuple(params)).rowcount)


class Database:
    def __init__(self, path: str | os.PathLike[str]):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._depth = 0
        # Called before every write while storage.py copies the database: the copying gives way, not the write.
        self.before_write: Callable[[], None] | None = None
        large = self.wal_large()            # before the first statement, which reads all of it
        # isolation_level=None -> autocommit; transactions are explicit via tx().
        self._conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        # One damaged byte in a text must not stop the start, or every answer that shows its row. SQLite's
        # own error also quotes the whole text, which can be a secret header, and it would end up in the log.
        self._conn.text_factory = lambda raw: raw.decode("utf-8", "replace")
        if large:
            self.autocheckpoint(0)          # before the first write below, which would copy all of it back
        if self.path != ":memory:" and not self._conn.execute("PRAGMA page_count").fetchone()[0]:
            # A new file: empty space in it can be given back in small steps from the start. This has no effect
            # after the next line. An existing file gets there when the user asks for it (storage.py).
            self._conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.execute("PRAGMA journal_size_limit=%d" % WAL_LIMIT)
        self._conn.execute("PRAGMA secure_delete=ON")       # what is deleted or replaced is overwritten in the file
        self._conn.executescript(SCHEMA)
        self._conn.executescript(code_store.SCHEMA)
        self._migrate()
        self._conn.execute(
            "INSERT OR IGNORE INTO settings(key, value) VALUES('schema_version', ?)", (str(SCHEMA_VERSION),)
        )
        from .vault import Vault

        self.vault = Vault(self)
        if self.path != ":memory:":
            # The database holds provider API keys (encrypted) and session hashes.
            with contextlib.suppress(OSError):
                os.chmod(self.path, 0o600)

    def _migrate(self) -> None:
        """Add columns that databases created by earlier builds lack (CREATE TABLE IF NOT
        EXISTS leaves an existing table as it is). New tables need nothing here: SCHEMA runs
        on every start, so a database from before ``message_images`` (the pictures a user
        attached to a chat message; ``messages.image`` stays the one screenshot of a tool
        call) simply gains the empty table."""
        columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(sessions)").fetchall()}
        if "key_hash" not in columns:
            # NULL = a cookie-only session issued before session keys existed (see auth.py).
            self._conn.execute("ALTER TABLE sessions ADD COLUMN key_hash TEXT")
        columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(providers)").fetchall()}
        if "protocol" not in columns:
            # Wire protocol of the endpoint: 'openai' (chat/completions) | 'anthropic' (Messages
            # API). Every provider that existed before the column spoke the OpenAI protocol.
            self._conn.execute("ALTER TABLE providers ADD COLUMN protocol TEXT DEFAULT 'openai'")
        self._conn.execute("UPDATE providers SET protocol='openai' WHERE protocol IS NULL OR protocol=''")
        columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(programs)").fetchall()}
        if "brain_review" not in columns:
            # First-start brain structure review: 'off' | 'pending' | 'done' (brain_review.py).
            # Programs that existed before the feature never get an automatic review.
            self._conn.execute("ALTER TABLE programs ADD COLUMN brain_review TEXT DEFAULT 'off'")
        if "position" not in columns:
            # Place of the program in the program list (sidebar, Grid View, every program list of the
            # API), ascending; set by PUT /api/programs/order. Gaps are allowed (a delete leaves one).
            self._conn.execute("ALTER TABLE programs ADD COLUMN position INTEGER")
        self._number_unplaced_programs()
        if "avatar_version" not in columns:
            # Version of the program's picture (program_avatars.version); NULL = no picture, the UI
            # shows the initials. A copy kept on the program row so the Program JSON needs no join.
            self._conn.execute("ALTER TABLE programs ADD COLUMN avatar_version TEXT")
        self._reconcile_avatars()
        if "local_network" not in columns:
            # The program's "Local network access" list (JSON list of entries such as
            # "192.168.1.20:8080", cybertron_common.localnet); NULL = none. Mirrors LOCALNET= in
            # gridctl's <slug>.conf. Every program of an older database starts with none: the home
            # network is closed to programs from this version on.
            self._conn.execute("ALTER TABLE programs ADD COLUMN local_network TEXT")
        if "host_gpu_tools" not in columns:
            # "GPU tools" of a program (gpu.py); NULL = off. gpu_jobs refers to programs by slug and creation
            # time, not by id: an older version on this database may delete a program and use its id again.
            self._conn.execute("ALTER TABLE programs ADD COLUMN host_gpu_tools INTEGER")
        if "outside_cards" not in columns:
            # 1 together with approval_mode 'ask' = the third choice, "outside": a card before anything leaves
            # Cybertron (runtime.needs_approval). An older version reads 'ask' and asks for everything.
            self._conn.execute("ALTER TABLE programs ADD COLUMN outside_cards INTEGER")
        self._reconcile_templates()
        columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(resources)").fetchall()}
        # MCP servers (kind 'mcp'): ``mcp`` = configuration incl. secret headers/env (JSON),
        # ``mcp_state`` = cached tool list, server info and last error (JSON). NULL for every
        # other kind. program_id 0 = a shared resource (applies to every program), like brain_meta.
        # ``delivery``: who gets the values of ``env``. NULL or 'program' = the program, in its environment; 'server' =
        # only the server, which puts them into requests itself (secret_requests.py).
        for name in ("mcp", "mcp_state", "delivery"):
            if name not in columns:
                self._conn.execute(f"ALTER TABLE resources ADD COLUMN {name} TEXT")
        # shared_audience (audience.py): who a shared brain file or shared resource is shared
        # with. No row = every program, so every item of an older database keeps applying to
        # every program; the table itself comes from SCHEMA. Only a repair here.
        self._reconcile_audience()
        # team_* (teams.py, team_messages.py): an older version, which does not know these tables, may have
        # created or deleted programs on this database. They refer to nothing in the SQL sense, so that it can.
        self._reconcile_teams()
        # code_* (code_store.py): the same.
        self._reconcile_code()

    def _number_unplaced_programs(self) -> None:
        """Give every program without a position one after all placed programs, in id order. On the
        first start after the upgrade that is every program, so the list keeps the order it had
        (creation order); afterwards it only repairs a row written without a position."""
        rows = self._conn.execute("SELECT id FROM programs WHERE position IS NULL ORDER BY id").fetchall()
        if not rows:
            return
        top = self._conn.execute("SELECT COALESCE(MAX(position), 0) FROM programs").fetchone()[0]
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            for n, row in enumerate(rows, start=1):
                self._conn.execute("UPDATE programs SET position=? WHERE id=?", (int(top) + n, row["id"]))
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    def _reconcile_avatars(self) -> None:
        """Keep ``programs.avatar_version`` equal to the stored picture and drop pictures of programs
        that are gone. Both are written in one transaction by ProgramService; this only repairs a
        database edited by hand or restored from parts. Cheap: one row per program."""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute("DELETE FROM program_avatars WHERE program_id NOT IN (SELECT id FROM programs)")
            self._conn.execute(
                "UPDATE programs SET avatar_version=(SELECT version FROM program_avatars WHERE program_id=programs.id) "
                "WHERE avatar_version IS NOT (SELECT version FROM program_avatars WHERE program_id=programs.id)")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    def _reconcile_audience(self) -> None:
        from . import audience

        self._conn.execute("BEGIN IMMEDIATE")
        try:
            audience.reconcile(_Raw(self._conn))
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    def _reconcile_teams(self) -> None:
        from . import teams

        self._conn.execute("BEGIN IMMEDIATE")
        try:
            teams.reconcile(_Raw(self._conn))
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    def _reconcile_code(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            code_store.reconcile(_Raw(self._conn))
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    def _reconcile_templates(self) -> None:
        """Programs made from a team template. An older version does not know these tables: it can delete such a
        program and give its id to another one, and it can switch one to "acts on its own"."""
        raw = _Raw(self._conn)
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            # SELECT *, as in teams.reconcile: a start must not fail over a column that an old database lacks.
            programs = {r["id"]: r for r in raw.q("SELECT * FROM programs")}
            made = set()
            for row in raw.q("SELECT program_id, slug, created_at FROM team_template_programs"):
                program = programs.get(row["program_id"])
                if program is not None and (program["slug"], program.get("created_at")) == (row["slug"], row["created_at"]):
                    made.add(row["program_id"])
                else:
                    raw.x("DELETE FROM team_template_programs WHERE program_id=?", (row["program_id"],))
            raw.x("DELETE FROM team_template_files WHERE program_id NOT IN (SELECT program_id FROM team_template_programs)")
            for program in programs.values():
                # The safe side for both: nothing leaves without a card until the user chooses otherwise here.
                if (program["outside_cards"] or program["id"] in made) and program.get("approval_mode") != "ask":
                    raw.x("UPDATE programs SET approval_mode='ask', outside_cards=1 WHERE id=?", (program["id"],))
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    # -- queries ---------------------------------------------------------------------------
    def q(self, sql: str, params: Sequence[Any] = ()) -> list[dict]:
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            return [self.vault.open_row(dict(r)) for r in cur.fetchall()]

    def raw(self, sql: str, params: Sequence[Any] = ()) -> list[dict]:
        """The rows as they are stored, with their secrets encrypted."""
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, tuple(params)).fetchall()]

    def one(self, sql: str, params: Sequence[Any] = ()) -> dict | None:
        with self._lock:
            row = self._conn.execute(sql, tuple(params)).fetchone()
            return self.vault.open_row(dict(row)) if row is not None else None

    def x(self, sql: str, params: Sequence[Any] = ()) -> int:
        self._announce_write()
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            verb = sql.lstrip()[:7].upper()
            if verb.startswith("INSERT") or verb.startswith("REPLACE"):
                return int(cur.lastrowid or 0)
            return int(cur.rowcount)

    @contextlib.contextmanager
    def tx(self) -> Iterator["Database"]:
        """Atomic block. Nested blocks join the outer transaction."""
        self._announce_write()
        with self._lock:
            outer = self._depth == 0
            if outer:
                self._conn.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield self
            except BaseException:
                self._depth -= 1
                if outer:
                    self._conn.execute("ROLLBACK")
                raise
            else:
                self._depth -= 1
                if outer:
                    self._conn.execute("COMMIT")

    # -- settings helpers --------------------------------------------------------------------
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return row["value"] if row else default

    def set_setting(self, key: str, value: str | None) -> None:
        if value is None:
            self.x("DELETE FROM settings WHERE key=?", (key,))
        else:
            self.x(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def id_set(self, key: str) -> "PersistedIdSet":
        """A set of integer ids kept in ``settings[key]`` (survives a restart)."""
        return PersistedIdSet(self, key)

    # -- the write-ahead file, and room for storage.py -----------------------------------------
    def _announce_write(self) -> None:
        give_way = self.before_write
        if give_way is not None:
            give_way()

    def wal_bytes(self) -> int:
        try:
            return os.stat(self.path + "-wal").st_size
        except OSError:
            return 0

    def wal_large(self) -> bool:
        return self.wal_bytes() > WAL_LARGE

    def autocheckpoint(self, pages: int = AUTOCHECKPOINT) -> None:
        """0: this connection never copies the write-ahead file back by itself."""
        with self._lock:
            self._conn.execute("PRAGMA wal_autocheckpoint=%d" % pages)

    def space(self) -> dict:
        """What the file holds, in bytes. ``converted``: empty space can be given back in small steps."""
        with self._lock:
            # in this order: auto_vacuum can answer from memory until another statement has read the file
            free, pages, size, mode = (int(self._conn.execute("PRAGMA " + name).fetchone()[0])
                                       for name in ("freelist_count", "page_count", "page_size", "auto_vacuum"))
        return {"bytes": pages * size, "free_bytes": free * size, "wal_bytes": self.wal_bytes(), "converted": mode == 2}

    def small_write(self) -> None:
        """Changes nothing. After everything was copied back, a write is what makes the write-ahead file small."""
        self.x("UPDATE settings SET value=value WHERE key='schema_version'")

    def checkpoint(self) -> bool:
        """Everything from the log into the database, and the log emptied. True when that is done, and then it is on
        the disk: with ``synchronous=NORMAL`` a commit alone can still be lost when the power fails."""
        with self._lock:
            self._conn.execute("PRAGMA busy_timeout=2000")      # everything waits meanwhile, and it can be tried again
            try:
                return self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
            finally:
                self._conn.execute("PRAGMA busy_timeout=30000")

    def vacuum(self) -> bool:
        """Write the file anew, without what is left over in it. True when it is out of the log too."""
        self._announce_write()
        with self._lock:
            self._conn.execute("VACUUM")
            return self.checkpoint()

    def close(self) -> None:
        with self._lock:
            if self.wal_large() and hasattr(self._conn, "setconfig"):
                # Closing the last connection copies the whole file back, and systemd waits for 20 seconds only.
                # The next start finds the file and has it copied in the background (storage.py).
                with contextlib.suppress(sqlite3.Error):
                    self._conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            else:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self._conn.close()


class PersistedIdSet(set):
    """A ``set`` of positive integer ids that writes itself to ``settings[key]`` (a JSON list) on
    every change, so a mark survives a restart of the control server. Used for the programs whose
    env file could not be written (``ctx.env_dirty``): without it a failed write that removed a
    revoked shared secret would be forgotten on restart and never retried. An unreadable value
    starts empty."""

    def __init__(self, db: "Database", key: str):
        self._db = db
        self._key = key
        try:
            raw = json.loads(db.get_setting(key) or "[]")
        except ValueError:
            raw = []
        ids = {v for v in raw if isinstance(v, int) and not isinstance(v, bool) and v > 0} \
            if isinstance(raw, list) else set()
        super().__init__(ids)

    def _save(self) -> None:
        try:
            self._db.set_setting(self._key, json.dumps(sorted(self)) if self else None)
        except sqlite3.Error:
            pass                        # the in-memory mark still holds until the next restart

    def add(self, value: int) -> None:
        if value not in self:
            super().add(int(value))
            self._save()

    def discard(self, value: int) -> None:
        if value in self:
            super().discard(value)
            self._save()

    def remove(self, value: int) -> None:
        super().remove(value)
        self._save()

    def clear(self) -> None:
        if self:
            super().clear()
            self._save()
