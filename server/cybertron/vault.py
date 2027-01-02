"""The stored secrets, encrypted (SPEC section 4.7).

What is secret: the API key and the header values of a provider, the variables of a resource, and the headers and
variables of an MCP server. Each value is replaced by a token of ``secretbox`` in the column it always had, so the
names stay readable and everything that only needs those works without a key.

Two keys. The *data key* encrypts the values. It is in the database (``settings.secrets_keyring``), encrypted with
the *store key*, which never is: it is in the keystore of the computer (macOS Keychain, Windows DPAPI) and the
launcher hands it over after each start, or systemd-creds keeps it where no launcher does that. Root puts it into
``/run/cybertron-secrets``, which is memory. Another store key is therefore one small change, in one transaction.

States:
    ready    encrypts and decrypts
    plain    nothing is encrypted yet and no key has come: old values work, new secrets are refused
    locked   there are encrypted values and no key for them: they stay as they are, and nothing that needs them works

Reading is done by ``Database`` itself: a row that is read has the values in it, so no reader has to think of this.
A value that cannot be decrypted stays a token; ``unreadable`` recognises it. It is kept as it is when its row is
saved, never sent anywhere, and no new key is ever made while one exists. Writing is explicit: ``seal_provider``,
``seal_env``, ``seal_mcp``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from . import secretbox
from .secretbox import BadSecret, CryptoUnavailable, is_token, key_id

log = logging.getLogger("cybertron.vault")

# settings: {"v", "store", "kek_id", "dek", "dek_id"}, and "local": {"kek_id", "dek"} from when the key of the keystore
# has come until root has deleted its own: so long either of them opens the data key.
RING = "secrets_keyring"
ANEW = "secrets_written_anew"       # settings: "1" when storage.py has done that, and only the log is still to be emptied
CLEANED = "secrets_cleaned"         # settings: "1" once what was there before encryption is out of the file
BEHIND = "secrets_env_behind"       # settings: "1" when env files were written while the secrets were locked
LOST = "secrets_lost"               # settings: what a reset has removed and the user has to enter again
RING_PURPOSE = "keyring.data-key"
STORES = ("host", "local", "fake")
COLUMNS = ("api_key", "headers", "env", "mcp")
VACUUM_MAX_BYTES = 1024 * 1024 * 1024
CACHE_ENTRIES = 4096
_KEY_RE = re.compile(r"[0-9a-f]{64}")

LOCKED = "secrets_locked"           # the code of the answer (SPEC 4.3)
NO_KEY = ("Cybertron has no key to protect secrets with yet, so new API keys and passwords cannot be saved. Start Cybertron "
          "with its usual shortcut on your computer, or restart it. What is stored keeps working.")
AWAY = {
    "host": ("The stored API keys and passwords are locked: their key is in the keystore of your computer and has not "
             "arrived. Start Cybertron with its usual shortcut on that computer. Nothing is lost."),
    "local": ("The stored API keys and passwords are locked: the key that this machine keeps for them is missing or is "
              "another one. Restart Cybertron. If this database came from another machine, they have to be entered again."),
    "fake": "The stored API keys and passwords are locked: the key of this simulation is missing or is another one.",
}
DAMAGED = ("The stored API keys and passwords are locked: the record of their key in the database is damaged or missing. "
           "Restore a backup of the database, or enter them again.")
NO_CIPHER = "The stored API keys and passwords are locked: encryption does not work on this machine. Nothing was changed."
NOT_DONE = ("The stored API keys and passwords could not be encrypted. They are unchanged and keep working, and Cybertron "
            "tries again. New ones cannot be saved until then.")


class SecretsLocked(Exception):
    """A secret is needed or has to be stored, and that is not possible now. The attributes are for the answer."""

    status = 503
    code = LOCKED


def unreadable(value: object) -> bool:
    """A value that came out of the database still encrypted."""
    return is_token(value)


def any_unreadable(values: object) -> bool:
    return isinstance(values, dict) and any(is_token(value) for value in values.values())


def _object(text: object) -> dict | None:
    try:
        data = json.loads(text) if isinstance(text, str) else None
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _dumps(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


Change = Callable[[str, str], "str | None"]         # (value, purpose) -> the new value; None: leave it out


def _map(values: object, kind: str, change: Change) -> dict:
    out = {}
    for name, value in values.items() if isinstance(values, dict) else ():
        if isinstance(value, str) and value:
            name_part = name if kind.endswith("env") else name.lower()
            value = change(value, "%s:%s" % (kind, name_part))
            if value is None:
                continue
        out[name] = value
    return out


def convert(column: str, text: object, change: Change) -> object:
    """A column with every secret in it changed; the same object when nothing was."""
    if not isinstance(text, str) or not text:
        return text
    if column == "api_key":
        new = change(text, "provider.api_key")
        return "" if new is None else new
    data = _object(text)
    if data is None:
        return text
    if column == "headers":
        new = _map(data, "provider.header", change)
    elif column == "env":
        new = _map(data, "resource.env", change)
    else:
        new = dict(data)
        for part, kind in (("headers", "mcp.header"), ("env", "mcp.env")):
            if isinstance(data.get(part), dict):
                new[part] = _map(data[part], kind, change)
    return text if new == data else _dumps(new)


class Copy:
    """A copy of the database that the updater keeps, opened for as long as it takes to change it. What ``Database``
    does when it is opened, like adding a column, is not done here: the version the copy belongs to may come back."""

    def __init__(self, path: Path):
        # A log that belongs to it is read and then removed. Never creates a file.
        self.path = path
        self.conn = sqlite3.connect("%s?mode=rw" % path.resolve().as_uri(), uri=True, timeout=5, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.text_factory = lambda raw: raw.decode("utf-8", "replace")
        self.conn.execute("PRAGMA secure_delete=ON")

    def q(self, sql: str, params: tuple = ()) -> list[dict]:
        return [dict(row) for row in self.conn.execute(sql, params).fetchall()]

    def x(self, sql: str, params: tuple = ()) -> None:
        self.conn.execute(sql, params)

    @contextlib.contextmanager
    def tx(self) -> Iterator[None]:
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    def get_setting(self, key: str) -> str | None:
        return next((row["value"] for row in self.q("SELECT value FROM settings WHERE key=?", (key,))), None)

    def set_setting(self, key: str, value: str) -> None:
        self.x("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def checkpoint(self) -> bool:
        """For ``Scrubber``; ``finish`` does more."""
        return True

    def texts_changed(self) -> None:
        """From ``Scrubber``, in its transaction: the file has to be written anew once more."""
        self.x("DELETE FROM settings WHERE key=?", (CLEANED,))

    def cleaned(self) -> bool:
        return self.get_setting(CLEANED) == "1"

    def finish(self) -> bool:
        """Without leftovers, and in one file. False when it is too large to be written anew."""
        self.x("DELETE FROM settings WHERE key=?", (CLEANED,))
        small = os.path.getsize(self.path) <= VACUUM_MAX_BYTES
        if small:
            self.conn.execute("VACUUM")
        self.conn.execute("PRAGMA journal_mode=DELETE")
        if small:
            self.set_setting(CLEANED, "1")
        return small

    def close(self) -> None:
        self.conn.close()


class KeyFolder:
    """The store keys, where root has put them: ``host.key`` and ``local.key``, each 64 hexadecimal digits."""

    def __init__(self, folder: str | os.PathLike):
        self.folder = Path(folder)

    def get(self) -> dict[str, bytes]:
        found = {}
        for store in ("host", "local"):
            with contextlib.suppress(OSError, ValueError):
                text = (self.folder / (store + ".key")).read_text(encoding="ascii").strip()
                if _KEY_RE.fullmatch(text):
                    found[store] = bytes.fromhex(text)
        return found


class FakeKeys(KeyFolder):
    """For a simulation (``CYBERTRON_FAKE=1``) and tests: no keystore, so the key is a file in the data folder. That
    protects nothing, and a simulation has nothing to protect. Never used on an installed grid."""

    def __init__(self, folder: str | os.PathLike, create: bool = True):
        super().__init__(folder)
        self.create = create

    def get(self) -> dict[str, bytes]:
        found = super().get()
        out = {"host": found["host"]} if "host" in found else {}
        if "local" in found:
            out["fake"] = found["local"]
        return out

    def make(self) -> None:
        """Only when nothing was ever encrypted; asked for by ``Vault``."""
        if self.create:
            self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            with contextlib.suppress(FileExistsError):
                descriptor = os.open(self.folder / "local.key", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "w", encoding="ascii") as handle:
                    handle.write(secretbox.new_key().hex() + "\n")


class Vault:
    def __init__(self, db: Any):
        self.db = db
        self.state, self.reason, self.store = "plain", NO_KEY, None
        self.keys: KeyFolder | None = None
        self.loose_copies: set[str] = set()             # copies with encrypted secrets that could not be compacted
        self._rewrapped = False
        self._key: bytes | None = None                  # the data key
        self._cache: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._lock = threading.Lock()

    # -- the key ring ------------------------------------------------------------------------------
    def _ring(self) -> dict | None:
        """None: there is none. {}: it cannot be used."""
        text = self.db.get_setting(RING)
        if text is None:
            return None
        ring = _object(text) or {}
        good = (ring.get("v") == 1 and ring.get("store") in STORES and is_token(ring.get("dek"))
                and isinstance(ring.get("kek_id"), str) and isinstance(ring.get("dek_id"), str))
        return ring if good else {}

    @staticmethod
    def _ring_part(store_key: bytes, data_key: bytes) -> dict:
        return {"kek_id": key_id(store_key), "dek": secretbox.seal(store_key, data_key.hex(), RING_PURPOSE)}

    @staticmethod
    def _make_ring(store: str, store_key: bytes, data_key: bytes, local: dict | None = None) -> str:
        ring = {"v": 1, "store": store, "dek_id": key_id(data_key), **Vault._ring_part(store_key, data_key)}
        return _dumps({**ring, "local": local} if local else ring)

    @staticmethod
    def _local_wrap(ring: dict) -> dict | None:
        """The data key encrypted with root's own key, while that one exists."""
        wrap = {"kek_id": ring["kek_id"], "dek": ring["dek"]} if ring["store"] == "local" else ring.get("local")
        return wrap if isinstance(wrap, dict) and isinstance(wrap.get("kek_id"), str) and is_token(wrap.get("dek")) else None

    @classmethod
    def _open_ring(cls, ring: dict, keys: Iterable[bytes]) -> bytes | None:
        for store_key in keys:
            for wrap in (ring, cls._local_wrap(ring)):
                if wrap is not None and key_id(store_key) == wrap["kek_id"]:
                    with contextlib.suppress(BadSecret, ValueError):
                        data_key = bytes.fromhex(secretbox.unseal(store_key, wrap["dek"], RING_PURPOSE))
                        if len(data_key) == secretbox.KEY_BYTES and key_id(data_key) == ring["dek_id"]:
                            return data_key
        return None

    def waits_for_root(self) -> str | None:
        """The id of the key of the keystore, when root can delete its own now."""
        ring = self._ring()
        if self.state != "ready" or self.store != "host" or not ring or self.keys is None:
            return None
        return ring["kek_id"] if "local" in ring or "local" in self.keys.get() else None

    def host_key(self) -> str | None:
        """The id of the key of the keystore, when the secrets here depend on it: root has to have written that down."""
        ring = self._ring()
        return ring["kek_id"] if self.state == "ready" and self.store == "host" and ring and self.keys is not None else None

    def needs_no_host_key(self) -> bool:
        """Nothing here is encrypted with a key of the keystore: nothing at all, or only with root's own."""
        text = self.db.get_setting(RING)
        return text is None and self.state == "plain" or bool((self._ring() or {}).get("store") == "local" and self.state == "ready")

    def root_is_done(self) -> None:
        ring = self._ring()
        if ring and ring["store"] == "host" and "local" in ring:
            self.db.set_setting(RING, _dumps({name: value for name, value in ring.items() if name != "local"}))

    def _set(self, state: str, reason: str = "", store: str | None = None, key: bytes | None = None) -> None:
        with self._lock:
            if key != self._key:
                self._cache.clear()
            self.state, self.reason, self.store, self._key = state, reason, store, key

    def unlock(self, *, may_change_store: bool = True) -> bool:
        """Look for the key, and encrypt what is not encrypted yet. Safe to call at any time and as often as one
        likes; True when something changed for those who read. Never raises: a grid whose secrets are locked has to
        start, so that it can say so."""
        before, self._rewrapped = (self.state, self.reason, self.store), False
        try:
            self._unlock(may_change_store)
        except CryptoUnavailable:
            log.error("the self-test of the cipher failed")
            self._set("locked" if self._has_tokens() else "plain", NO_CIPHER)
        except (sqlite3.Error, OSError) as exc:
            log.error("encrypting the stored secrets failed: %s", type(exc).__name__)
            if self._key is None:
                self._set("locked" if self._has_tokens() else "plain", NOT_DONE)
        return self._rewrapped or (self.state, self.reason, self.store) != before

    def _unlock(self, may_change_store: bool) -> None:
        secretbox.check()
        keys = self.keys.get() if self.keys is not None else {}
        ring = self._ring()
        if ring is None:
            if self._has_tokens():
                return self._set("locked", DAMAGED)     # a new key would not open them
            if not keys and isinstance(self.keys, FakeKeys):
                self.keys.make()
                keys = self.keys.get()
            if not keys:
                return self._set("plain", NO_KEY)
            store = next(name for name in STORES if name in keys)
            data_key = secretbox.new_key()
            with self.db.tx():                          # the ring and the first tokens: both or none
                # With both keys here, either of them has to open it until root has deleted its own (``waits_for_root``).
                local = self._ring_part(keys["local"], data_key) if store == "host" and "local" in keys else None
                self.db.set_setting(RING, self._make_ring(store, keys[store], data_key, local))
                self._seal_plain(self.db.raw, self.db.x, data_key)
                self.db.set_setting(CLEANED, None)
                self.db.set_setting(ANEW, None)
            return self._set("ready", "", store, data_key)
        if not ring:
            return self._set("locked", DAMAGED)
        data_key = self._key if self._key is not None and key_id(self._key) == ring["dek_id"] else self._open_ring(ring, keys.values())
        if data_key is None:
            return self._set("locked", AWAY[ring["store"]], ring["store"])
        store, host, local = ring["store"], keys.get("host"), self._local_wrap(ring)
        if host is None or key_id(host) != ring["kek_id"]:
            if host is not None and may_change_store and (store != "host" or local):
                # Also when another one was there before: until root has deleted its key, none of them is final.
                self.db.set_setting(RING, self._make_ring("host", host, data_key, local))
                store, self._rewrapped = "host", True
            elif store == "host" and local:
                store = "local"                         # which is what has opened it
        if self._plain_left(self.db.raw):               # written by an older version, or by hand
            with self.db.tx():
                if self._seal_plain(self.db.raw, self.db.x, data_key):
                    self.db.set_setting(CLEANED, None)
                    self.db.set_setting(ANEW, None)
        self._set("ready", "", store, data_key)

    # -- walking through a database ------------------------------------------------------------------
    @staticmethod
    def _rows(q: Callable) -> Iterator[tuple[str, int, dict]]:
        for table, wanted in (("providers", ("api_key", "headers")), ("resources", ("env", "mcp"))):
            there = {row["name"] for row in q("PRAGMA table_info(%s)" % table)}
            columns = [name for name in wanted if name in there]        # an older copy may not have all of them
            if not columns:
                continue
            for row in q("SELECT id, %s FROM %s" % (", ".join(columns), table)):
                yield table, row["id"], {name: row[name] for name in columns}

    @classmethod
    def _walk(cls, q: Callable, change: Change) -> Iterator[tuple[str, int, dict]]:
        """The rows in which something changes, with the new columns."""
        for table, rid, columns in cls._rows(q):
            new = {name: convert(name, text, change) for name, text in columns.items()}
            new = {name: text for name, text in new.items() if text is not columns[name]}
            if new:
                yield table, rid, new

    @classmethod
    def _plain_left(cls, q: Callable) -> bool:
        found: list[bool] = []
        for _ in cls._walk(q, lambda value, purpose: value if is_token(value) else found.append(True) or value):
            pass
        return bool(found)

    def _has_tokens(self) -> bool:
        found: list[bool] = []
        with contextlib.suppress(sqlite3.Error):
            for _ in self._walk(self.db.raw, lambda value, purpose: found.append(True) or value if is_token(value) else value):
                pass
        return bool(found)

    @classmethod
    def _seal_plain(cls, q: Callable, x: Callable, data_key: bytes) -> int:
        """Every value that is not a token becomes one. Each is decrypted again before it replaces the old one."""
        def change(value: str, purpose: str) -> str:
            if is_token(value):
                return value
            token = secretbox.seal(data_key, value, purpose)
            if secretbox.unseal(data_key, token, purpose) != value:
                raise CryptoUnavailable("a value did not come back")
            return token
        changed = list(cls._walk(q, change))
        for table, rid, new in changed:
            x("UPDATE %s SET %s WHERE id=?" % (table, ", ".join(name + "=?" for name in new)), (*new.values(), rid))
        return len(changed)

    # -- reading and writing single values ------------------------------------------------------------
    def _opened(self, value: str, purpose: str) -> str:
        if not is_token(value):
            return value
        with self._lock:
            key, known = self._key, self._cache.get((value, purpose))
            if known is not None:
                self._cache.move_to_end((value, purpose))
                return known
        if key is None:
            return value
        try:
            text = secretbox.unseal(key, value, purpose)
        except (BadSecret, CryptoUnavailable):
            return value
        with self._lock:
            if key is self._key:
                self._cache[(value, purpose)] = text
                while len(self._cache) > CACHE_ENTRIES:
                    self._cache.popitem(last=False)
        return text

    def open_row(self, row: dict) -> dict:
        """Called by ``Database`` for every row it returns."""
        for name in COLUMNS:
            text = row.get(name)
            if isinstance(text, str) and secretbox.PREFIX in text:
                row[name] = convert(name, text, self._opened)
        return row

    def _sealer(self) -> Change:
        """Tokens stay: those are values that could not be read. What is stored already stays as it is stored. Before
        there is a key, everything but a new secret can be saved that way; and with one, a save that changes no
        secret is none for ``Guard.stamp`` either, so the old conversations are not gone through again."""
        key = self._key if self.state == "ready" else None
        known: dict[tuple[str, str], str] = {}

        def note(value: str, purpose: str) -> str:
            known.setdefault((self._opened(value, purpose), purpose), value)
            return value
        for _ in self._walk(self.db.raw, note):
            pass

        def change(value: str, purpose: str) -> str:
            if is_token(value):
                return value
            old = known.get((value, purpose))
            if old is not None and (key is None or is_token(old)):
                return old
            if key is None:
                raise SecretsLocked(self.reason)
            return secretbox.seal(key, value, purpose)
        return change

    def _sealed(self, column: str, text: str) -> str:
        try:
            return convert(column, text, self._sealer())        # type: ignore[return-value]
        except CryptoUnavailable:
            raise SecretsLocked(NO_CIPHER) from None

    def seal_provider(self, values: dict) -> dict:
        """Column values for ``providers``. Raises SecretsLocked."""
        return {name: self._sealed(name, value) if name in ("api_key", "headers") and isinstance(value, str) else value
                for name, value in values.items()}

    def seal_env(self, env: dict) -> str:
        return self._sealed("env", _dumps(env))

    def seal_mcp(self, cfg: dict) -> str:
        return self._sealed("mcp", _dumps(cfg))

    # -- what cannot be read ---------------------------------------------------------------------------
    def problems(self) -> list[dict]:
        """``[{"kind": "provider"|"resource", "id", "name", "fields": [names]}]``: values that no key at hand
        opens. Names only."""
        fields: list[str] = []

        def change(value: str, purpose: str) -> str:
            if is_token(self._opened(value, purpose)):
                fields.append("API key" if purpose == "provider.api_key" else purpose.partition(":")[2])
            return value
        out = []
        for table, rid, columns in self._rows(self.db.raw):
            fields.clear()
            for name, text in columns.items():
                convert(name, text, change)
            if fields:
                row = self.db.one("SELECT name FROM %s WHERE id=?" % table, (rid,)) or {}
                out.append({"kind": table[:-1], "id": rid, "name": str(row.get("name") or ""), "fields": list(fields)})
        return out

    def lost(self) -> list[dict]:
        try:
            found = json.loads(self.db.get_setting(LOST) or "[]")
        except ValueError:
            return []
        return [one for one in found if isinstance(one, dict)] if isinstance(found, list) else []

    def reset(self) -> list[dict]:
        """Remove every value that cannot be read, so that they can be entered again; what can be read stays. Only
        when the user has asked for exactly this: it is the one way in which a secret is given up."""
        gone = self.problems()
        with self.db.tx():
            def change(value: str, purpose: str) -> str | None:
                return None if is_token(self._opened(value, purpose)) else value
            for table, rid, new in list(self._walk(self.db.raw, change)):
                self.db.x("UPDATE %s SET %s WHERE id=?" % (table, ", ".join(name + "=?" for name in new)), (*new.values(), rid))
            if self.state != "ready":
                self.db.set_setting(RING, None)
            self.db.set_setting(LOST, _dumps([*self.lost(), *gone]) if gone or self.lost() else None)
        if self.state != "ready":
            self._set("plain", NO_KEY)
        return gone

    def forget_lost(self) -> None:
        self.db.set_setting(LOST, None)

    # -- what was there before -------------------------------------------------------------------------
    def cleaned(self) -> bool:
        return self.state != "ready" or self.db.get_setting(CLEANED) == "1"

    def clean(self) -> bool:
        """After encrypting: what SQLite has only marked as free can still hold the old values, and so can its log.
        True when that is done. ``secure_delete`` is on for every connection of the server, so this is about older leftovers.
        Nothing else gets at the database until it has ended, so ``Keeper`` chooses a quiet moment."""
        if self.cleaned():
            return True
        try:
            if self.db.get_setting(ANEW) == "1":
                if not self.db.checkpoint():
                    return False
                with self.db.tx():
                    self.db.set_setting(CLEANED, "1")
                    self.db.set_setting(ANEW, None)
                return True
            if self.db.path != ":memory:":
                size = os.path.getsize(self.db.path)
                if size > VACUUM_MAX_BYTES or shutil.disk_usage(os.path.dirname(self.db.path) or ".").free < 3 * size:
                    log.warning("the database is not compacted after encrypting: it is too large, or the disk is too full")
                    self.db.checkpoint()
                    return False
            if not self.db.vacuum():            # somebody reads what is in the log
                return False
            self.db.set_setting(CLEANED, "1")
            return True
        except (sqlite3.Error, OSError) as exc:
            log.warning("compacting the database after encrypting failed: %s", type(exc).__name__)
            return False

    def written_anew(self) -> None:
        """storage.py has done what ``clean`` does, since the secrets were encrypted, and also with a large file. The log
        still has to be emptied, which ``clean`` does, perhaps only after the next start."""
        if not self.cleaned():
            self.db.set_setting(ANEW, "1")

    def seal_copy(self, path: str | os.PathLike) -> bool:
        """A copy of the database that the updater keeps (``update/previous.db``, ``update/replaced``): the same for
        its secrets, with the key ring of this one. Never while an upgrade may still need the copy. True when
        nothing in it is readable without the store key of today."""
        path, ring, key = Path(path), self.db.get_setting(RING), self._key
        try:
            if self.state != "ready" or not ring or key is None or not stat.S_ISREG(os.lstat(path).st_mode):
                return False
            with contextlib.closing(Copy(path)) as copy:
                conn, q = copy.conn, copy.q
                old = _object(next((row["value"] for row in q("SELECT value FROM settings WHERE key=?", (RING,))), None))
                if old is not None and old.get("dek_id") != key_id(key):
                    if self._plain_left(q):             # of other keys: nothing here can open or encrypt it
                        return False
                    if not copy.cleaned():              # but texts in it were changed
                        self.compact_copy(copy)
                    return True
                if old == _object(ring) and not self._plain_left(q) and copy.cleaned():
                    self.loose_copies.discard(str(path))
                    return True
                with copy.tx():
                    copy.set_setting(RING, ring)
                    self._seal_plain(q, conn.execute, key)
                self.compact_copy(copy)
            return True
        except (sqlite3.Error, OSError, CryptoUnavailable) as exc:
            log.warning("the secrets in an older copy of the database could not be encrypted: %s", type(exc).__name__)
            return False

    def compact_copy(self, copy: Copy) -> None:
        """Its secrets are encrypted already, so it does no harm to what follows when this has to be tried again."""
        self.loose_copies.add(str(copy.path))
        try:
            if copy.finish():
                self.loose_copies.discard(str(copy.path))
        except (sqlite3.Error, OSError) as exc:
            log.warning("compacting an older copy of the database failed: %s", type(exc).__name__)

    # -- for others --------------------------------------------------------------------------------------
    def public(self) -> dict:
        """``GET /api/secrets``."""
        problems = self.problems()
        return {"state": self.state, "store": self.store, "message": self.reason, "unreadable": problems, "lost": self.lost(),
                "compacted": self.state == "ready" and self.cleaned() and not self.loose_copies}
