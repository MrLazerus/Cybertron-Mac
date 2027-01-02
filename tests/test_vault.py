"""server/cybertron/vault.py and secrets_keeper.py: stored secrets encrypted, moved over from older databases, locked
without their key, and never lost. The keystores are folders with throw-away keys."""

from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from cybertron import api_resources, secret_guard, secretbox, secrets_keeper, vault
from cybertron.db import Database
from cybertron.gridctl import GridctlError
from cybertron.llm import LLMClient, LLMError


def made_up(kind: str = "value") -> str:
    """Looks like nothing a scanner knows, and is another one each time."""
    return "%s-%s" % (kind, secrets.token_hex(12))


class VaultCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / "data" / "grid.db"
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        self.values = {name: made_up(name) for name in ("key", "header", "variable", "token", "mcpvar")}

    def put_key(self, store: str, key: bytes | None = None) -> bytes:
        key = key or secretbox.new_key()
        (self.run_dir / (store + ".key")).write_text(key.hex() + "\n")
        return key

    def open(self, unlock: bool = True) -> Database:
        db = Database(self.path)
        self.addCleanup(db.close)
        db.vault.keys = vault.KeyFolder(self.run_dir)
        if unlock:
            db.vault.unlock()
        return db

    def fill_plain(self, path: Path | None = None) -> None:
        """What a version before encryption has stored."""
        db = Database(path or self.path)
        db.x("INSERT INTO providers(name, api_key, headers) VALUES('one', ?, ?)",
             (self.values["key"], json.dumps({"X-Key": self.values["header"]})))
        db.x("INSERT INTO resources(program_id, name, kind, env) VALUES(1, 'site', 'url', ?)",
             (json.dumps({"TOKEN": self.values["variable"], "EMPTY": ""}),))
        db.x("INSERT INTO resources(program_id, name, kind, env, mcp) VALUES(0, 'srv', 'mcp', '{}', ?)",
             (json.dumps({"transport": "http", "url": "https://mcp.example.test", "headers": {"Authorization": self.values["token"]},
                          "env": {"V": self.values["mcpvar"]}}),))
        db.close()

    def read(self, db: Database) -> dict:
        provider = db.one("SELECT * FROM providers")
        own, shared = db.q("SELECT * FROM resources ORDER BY id")
        cfg = json.loads(shared["mcp"])
        return {"key": provider["api_key"], "header": json.loads(provider["headers"])["X-Key"],
                "variable": json.loads(own["env"])["TOKEN"], "token": cfg["headers"]["Authorization"], "mcpvar": cfg["env"]["V"]}

    def on_disk(self, folder: Path | None = None) -> bytes:
        return b"".join(p.read_bytes() for p in (folder or self.root / "data").rglob("*") if p.is_file())

    def assert_nothing_plain(self, folder: Path | None = None) -> None:
        data = self.on_disk(folder)
        for name, value in self.values.items():
            self.assertNotIn(value.encode(), data, name)


class MigrationTests(VaultCase):
    def test_an_old_database_is_encrypted_and_reads_the_same(self):
        self.fill_plain()
        self.assertIn(self.values["key"].encode(), self.on_disk())
        store_key = self.put_key("local")
        db = self.open()
        self.assertEqual((db.vault.state, db.vault.store), ("ready", "local"))
        self.assertEqual(self.read(db), self.values)
        self.assertTrue(db.vault.clean())
        self.assert_nothing_plain()
        self.assertNotIn(store_key.hex().encode(), self.on_disk())
        self.assertNotIn(db.vault._key.hex().encode(), self.on_disk())
        own = json.loads(db.raw("SELECT env FROM resources WHERE id=1")[0]["env"])
        self.assertEqual(own["EMPTY"], "")                      # nothing to hide, and "no value" stays visible
        self.assertEqual(list(own), ["TOKEN", "EMPTY"])

    def test_doing_it_again_changes_nothing(self):
        self.fill_plain()
        self.put_key("local")
        db = self.open()
        rows = db.raw("SELECT * FROM providers") + db.raw("SELECT * FROM resources") + db.raw("SELECT * FROM settings")
        self.assertFalse(db.vault.unlock())
        db.close()
        again = self.open()
        self.assertEqual(rows, again.raw("SELECT * FROM providers") + again.raw("SELECT * FROM resources") + again.raw("SELECT * FROM settings"))

    def test_an_interruption_leaves_all_or_nothing(self):
        self.fill_plain()
        self.put_key("local")
        db, seen = self.open(unlock=False), []
        real = db.x

        def failing(sql, params=()):
            if sql.startswith("UPDATE resources"):
                seen.append(sql)
                raise sqlite3.OperationalError("disk I/O error")
            return real(sql, params)
        with mock.patch.object(db, "x", failing):
            db.vault.unlock()
        self.assertTrue(seen)
        self.assertEqual(db.vault.state, "plain")
        self.assertIsNone(db.get_setting(vault.RING))
        self.assertEqual(self.read(db), self.values)
        self.assertEqual(db.raw("SELECT api_key FROM providers")[0]["api_key"], self.values["key"])
        db.vault.unlock()
        self.assertEqual(db.vault.state, "ready")
        self.assertEqual(self.read(db), self.values)

    def test_without_a_key_old_values_work_and_new_ones_are_refused(self):
        self.fill_plain()
        db = self.open()
        self.assertEqual(db.vault.state, "plain")
        self.assertEqual(self.read(db), self.values)
        with self.assertRaises(vault.SecretsLocked):
            db.vault.seal_provider({"api_key": made_up()})
        kept = json.dumps({"TOKEN": self.values["variable"]}, separators=(",", ":"))
        self.assertEqual(db.vault.seal_env({"TOKEN": self.values["variable"]}), kept)      # unchanged: can be saved
        self.assertEqual(db.vault.seal_provider({"name": "x", "api_key": ""}), {"name": "x", "api_key": ""})

    def test_what_an_older_version_writes_later_is_encrypted_too(self):
        self.fill_plain()
        self.put_key("local")
        self.open().close()
        late = made_up("late")
        conn = sqlite3.connect(self.path)
        conn.execute("UPDATE providers SET api_key=?", (late,))
        conn.commit()
        conn.close()
        db = self.open()
        self.assertEqual(db.one("SELECT api_key FROM providers")["api_key"], late)
        self.assertTrue(secretbox.is_token(db.raw("SELECT api_key FROM providers")[0]["api_key"]))
        self.assertEqual({**self.read(db), "key": ""}, {**self.values, "key": ""})

    def test_rows_that_are_no_json_are_left_alone(self):
        self.fill_plain()
        conn = sqlite3.connect(self.path)
        conn.execute("UPDATE providers SET headers='not json'")
        conn.execute("UPDATE resources SET env='[1]', mcp=NULL WHERE id=1")
        conn.commit()
        conn.close()
        self.put_key("local")
        db = self.open()
        self.assertEqual(db.vault.state, "ready")
        self.assertEqual(db.one("SELECT headers FROM providers")["headers"], "not json")
        self.assertEqual(db.one("SELECT env FROM resources WHERE id=1")["env"], "[1]")


class KeyTests(VaultCase):
    def ready(self, store: str = "local") -> bytes:
        self.fill_plain()
        key = self.put_key(store)
        self.open().close()
        return key

    def stored(self, db: Database) -> list:
        return db.raw("SELECT * FROM providers") + db.raw("SELECT * FROM resources") + db.raw("SELECT * FROM settings WHERE key=?", (vault.RING,))

    def test_no_key_or_another_one_locks_and_changes_nothing(self):
        key = self.ready()
        for what in ("missing", "another", "broken"):
            with self.subTest(what):
                (self.run_dir / "local.key").unlink(missing_ok=True)
                if what == "another":
                    self.put_key("local")
                elif what == "broken":
                    (self.run_dir / "local.key").write_text("zz" * 32)
                db = self.open(unlock=False)
                before = self.stored(db)
                db.vault.unlock()
                self.assertEqual(db.vault.state, "locked")
                self.assertTrue(db.vault.reason)
                self.assertEqual(self.stored(db), before)
                for value in self.read(db).values():
                    self.assertTrue(vault.unreadable(value))
                with self.assertRaises(vault.SecretsLocked):
                    db.vault.seal_provider({"api_key": made_up()})
                kept = db.one("SELECT env FROM resources WHERE id=1")["env"]
                self.assertEqual(json.loads(db.vault.seal_env(json.loads(kept))), json.loads(before[1]["env"]))
                self.put_key("local", key)                      # it comes later: everything is back
                self.assertTrue(db.vault.unlock())
                self.assertEqual(self.read(db), self.values)
                db.close()

    def test_a_lost_or_damaged_ring_never_gets_a_new_key(self):
        self.ready()
        for ring in (None, "{}", "not json", '{"v":1}'):
            with self.subTest(ring):
                db = self.open(unlock=False)
                good = db.get_setting(vault.RING)
                db.set_setting(vault.RING, ring)
                db.vault.unlock()
                self.assertEqual(db.vault.state, "locked")
                self.assertEqual(db.get_setting(vault.RING), ring)
                db.set_setting(vault.RING, good)
                db.vault.unlock()
                self.assertEqual(self.read(db), self.values)
                db.close()

    def test_one_damaged_value_does_not_lock_the_others(self):
        self.ready()
        db = self.open()
        token = db.raw("SELECT api_key FROM providers")[0]["api_key"]
        db.x("UPDATE providers SET api_key=?", (token[:-3] + ("AAA" if token[-3:] != "AAA" else "BBB"),))
        self.assertEqual(db.vault.state, "ready")
        self.assertEqual({**self.read(db), "key": ""}, {**self.values, "key": ""})
        self.assertEqual(db.vault.problems(), [{"kind": "provider", "id": 1, "name": "one", "fields": ["API key"]}])
        self.assertEqual(db.vault.reset(), [{"kind": "provider", "id": 1, "name": "one", "fields": ["API key"]}])
        self.assertEqual(db.vault.state, "ready")
        self.assertEqual(self.read(db), {**self.values, "key": ""})

    def test_a_value_cannot_be_moved_to_another_field(self):
        self.ready()
        db = self.open()
        token = db.raw("SELECT api_key FROM providers")[0]["api_key"]
        db.x("UPDATE resources SET env=? WHERE id=1", (json.dumps({"SHOW": token}),))
        self.assertEqual(json.loads(db.one("SELECT env FROM resources WHERE id=1")["env"])["SHOW"], token)

    def test_going_over_to_the_keystore_of_the_computer(self):
        self.ready()
        host = self.put_key("host")
        db = self.open(unlock=False)
        tokens = db.raw("SELECT * FROM resources")
        db.vault.unlock(may_change_store=False)
        self.assertEqual(db.vault.store, "local")
        db.vault.unlock()
        self.assertEqual(db.vault.store, "host")
        self.assertEqual(json.loads(db.get_setting(vault.RING))["kek_id"], secretbox.key_id(host))
        self.assertEqual(db.raw("SELECT * FROM resources"), tokens)
        self.assertEqual(self.read(db), self.values)
        db.close()
        (self.run_dir / "local.key").unlink()
        self.assertEqual(self.read(self.open()), self.values)

    def test_with_both_keys_at_the_first_time_either_opens_it(self):
        self.fill_plain()
        self.put_key("local")
        self.put_key("host")
        db = self.open()
        self.assertEqual((db.vault.store, db.vault.waits_for_root()), ("host", db.vault.host_key()))
        for name in ("host", "local"):
            key = (self.run_dir / (name + ".key")).read_text()
            (self.run_dir / (name + ".key")).unlink()
            self.assertEqual(self.read(self.open()), self.values, name)
            (self.run_dir / (name + ".key")).write_text(key)

    def test_a_cipher_that_does_not_work_changes_nothing(self):
        self.fill_plain()
        self.put_key("local")
        db = self.open(unlock=False)
        with mock.patch.object(secretbox, "check", side_effect=secretbox.CryptoUnavailable("x")):
            db.vault.unlock()
            self.assertEqual((db.vault.state, db.vault.reason), ("plain", vault.NO_CIPHER))
            with self.assertRaises(vault.SecretsLocked):
                db.vault.seal_provider({"api_key": made_up()})
        self.assertEqual(self.read(db), self.values)

    def test_a_model_call_with_a_locked_key_says_so_and_sends_nothing(self):
        self.ready()
        (self.run_dir / "local.key").unlink()
        row = self.open().one("SELECT * FROM providers")
        with self.assertRaisesRegex(LLMError, "encrypted") as caught:
            LLMClient(row)
        self.assertNotIn("cybsec1", str(caught.exception))

    def test_giving_up_removes_only_what_cannot_be_read(self):
        self.ready()
        (self.run_dir / "local.key").unlink()
        db = self.open()
        gone = db.vault.reset()
        self.assertEqual({(one["kind"], one["name"]) for one in gone}, {("provider", "one"), ("resource", "site"), ("resource", "srv")})
        self.assertEqual(db.one("SELECT api_key, headers FROM providers"), {"api_key": "", "headers": "{}"})
        self.assertEqual(json.loads(db.one("SELECT env FROM resources WHERE id=1")["env"]), {"EMPTY": ""})
        self.put_key("local")
        db.vault.unlock()
        self.assertEqual(db.vault.state, "ready")
        self.assertEqual(db.vault.lost(), gone)
        new = made_up()
        db.x("UPDATE providers SET api_key=?", (db.vault.seal_provider({"api_key": new})["api_key"],))
        self.assertEqual(db.one("SELECT api_key FROM providers")["api_key"], new)


class CopyTests(VaultCase):
    """The copies that the updater keeps."""

    def test_the_secrets_in_a_copy_are_encrypted_and_it_can_be_restored(self):
        copy = self.root / "data" / "update" / "previous.db"
        copy.parent.mkdir(parents=True)
        self.fill_plain(copy)
        self.fill_plain()
        self.put_key("local")
        db = self.open()
        db.vault.clean()
        self.assertTrue(db.vault.seal_copy(copy))
        self.assert_nothing_plain()
        before = copy.read_bytes()
        self.assertTrue(db.vault.seal_copy(copy))               # nothing left to do
        self.assertEqual(copy.read_bytes(), before)
        self.put_key("host")                                    # the copy goes over to the new key with the database
        db.vault.unlock()
        self.assertTrue(db.vault.seal_copy(copy))
        (self.run_dir / "local.key").unlink()
        restored = Database(copy)
        self.addCleanup(restored.close)
        restored.vault.keys = vault.KeyFolder(self.run_dir)
        restored.vault.unlock()
        self.assertEqual(self.read(restored), self.values)

    def test_an_older_copy_without_all_columns(self):
        copy = self.root / "data" / "update" / "previous.db"
        copy.parent.mkdir(parents=True)
        self.fill_plain(copy)
        conn = sqlite3.connect(copy)
        for table, column in (("resources", "mcp"), ("messages", "reasoning")):
            conn.execute("ALTER TABLE %s DROP COLUMN %s" % (table, column))
        conn.execute("INSERT INTO messages(program_id, role, kind, content, created_at) VALUES(1, 'user', 'text', ?, 'x')", (self.values["key"],))
        conn.execute("DROP TABLE audit")
        conn.commit()
        conn.close()
        self.put_key("local")
        db = self.open()
        self.assertTrue(db.vault.seal_copy(copy))
        with contextlib.closing(vault.Copy(copy)) as old:
            self.assertNotIn("mcp", old.q("SELECT * FROM resources")[0])
            self.assertTrue(secretbox.is_token(old.q("SELECT api_key FROM providers")[0]["api_key"]))
            self.assertTrue(asyncio.run(secret_guard.Scrubber(old, secret_guard.Guard(self.filled())).run(lambda: False)))
            old.finish()
        self.assert_nothing_plain(copy.parent)

    def filled(self) -> Database:
        path = self.root / "other" / "grid.db"
        self.fill_plain(path)
        db = Database(path)
        self.addCleanup(db.close)
        return db

    def test_a_copy_that_is_no_database_or_a_link_is_left_alone(self):
        self.put_key("local")
        db = self.open()
        odd = self.root / "odd.db"
        self.assertFalse(db.vault.seal_copy(odd))
        self.assertFalse(odd.exists())
        odd.write_bytes(b"not a database, and long enough to be looked at " * 40)
        before = odd.read_bytes()
        self.assertFalse(db.vault.seal_copy(odd))
        self.assertEqual(odd.read_bytes(), before)
        link = self.root / "link.db"
        link.symlink_to(self.path)
        self.assertFalse(db.vault.seal_copy(link))


class Grid:
    """Just enough of ``ctx`` for the keeper."""

    def __init__(self, db: Database, data_dir: Path):
        self.db, self.data_dir, self.is_frozen, self.fail = db, data_dir, False, ""
        self.calls: list[tuple] = []
        self.env: dict[str, str] = {}
        self.env_dirty: set[int] = set()
        self.updates = self.audit = self.events = self.gridctl = self.programs = self.runtime = self
        self.busy: list[dict] = []
        self.at_adoption = lambda: None
        self.recorded: str | None = None                        # what root has written down
        self.at_status = lambda: None
        self.teams = None
        self.waits = ""                                         # an upgrade waits for the programs

    def frozen(self):
        return self.is_frozen

    def hold(self):
        return "running" if self.is_frozen else self.waits

    def busy_programs(self):
        return self.busy

    def log(self, *args):
        self.calls.append(("audit", *args))

    def publish(self, *args):
        self.calls.append(("event", *args))

    def unclear_access(self):
        return {}

    async def run(self, cmd, *args, stdin=None):
        self.calls.append((cmd, *args))
        if cmd == self.fail:
            raise GridctlError("gridctl %s failed: no" % cmd)
        if cmd == "secrets-adopt":
            self.at_adoption()
            self.recorded = args[0]
        if cmd == "program-env":
            self.env[args[0]] = stdin
        if cmd == "secrets-status":
            self.at_status()
        own = (self.data_dir.parent / "run" / "local.key").exists()
        return {"ok": True, "env": {"old": "etc", **{slug: "run" for slug in self.env}}, "key_id": self.recorded,
                "store": "host" if self.recorded else "local" if own else "none"}

    def ran(self, name):
        return [call for call in self.calls if call[0] == name]


class KeeperTests(VaultCase):
    def setUp(self):
        super().setUp()
        self.fill_plain()
        db = self.open(unlock=False)
        db.x("INSERT INTO programs(id, slug, name) VALUES(1, 'old', 'Old')")
        self.grid = Grid(db, self.root / "data")
        self.keeper = secrets_keeper.Keeper(self.grid)
        refresh = mock.patch("cybertron.teams.refresh")
        refresh.start()
        self.addCleanup(refresh.stop)

    def tick(self) -> bool:
        return asyncio.run(self.keeper.tick())

    def test_from_a_late_key_to_nothing_left_to_do(self):
        box = self.grid.db.vault
        self.assertFalse(self.tick())
        self.assertEqual(box.state, "plain")
        self.put_key("local")
        self.tick()
        self.assertEqual(self.grid.env, {"old": "TOKEN=%s\nEMPTY=\n" % self.values["variable"]})
        self.assertEqual(self.grid.ran("secrets-adopt"), [])
        host = self.put_key("host")
        self.tick()
        self.assertEqual(self.grid.ran("secrets-adopt"), [("secrets-adopt", secretbox.key_id(host))])
        (self.run_dir / "local.key").unlink()                   # what gridctl does then
        self.assertTrue(self.tick())
        self.assertEqual(len(self.grid.ran("program-env")), 1)
        self.assert_nothing_plain()

    def test_without_a_key_of_this_machine_root_records_the_other_one(self):
        """systemd-creds does not work there, so the first key is the one of the keystore."""
        host = secretbox.key_id(self.put_key("host"))
        copy = self.root / "data" / "update" / "previous.db"
        copy.parent.mkdir(parents=True)
        copy.write_bytes(b"damaged " * 400)                     # no reason to wait: nothing is deleted
        self.tick()
        self.assertEqual(self.grid.ran("secrets-adopt"), [("secrets-adopt", host)])
        copy.unlink()
        self.assertTrue(self.tick())
        self.keeper = secrets_keeper.Keeper(self.grid)          # after a restart of the server it asks, and that is all
        self.assertTrue(self.tick())
        self.assertTrue(self.tick())
        self.assertEqual(len(self.grid.ran("secrets-adopt")), 1)

    def noted(self, **more) -> None:
        """What root says: a key was handed over, and is neither recorded nor here."""
        real = self.grid.run

        async def run(cmd, *args, **given):
            return {**await real(cmd, *args, **given), "pending_id": "0" * 16, "host": False, **more}
        self.grid.run = run

    def test_a_note_about_a_key_that_was_never_used_is_removed(self):
        self.noted()
        self.tick()                                             # nothing is encrypted, and no key is here
        self.tick()
        self.assertEqual(len(self.grid.ran("secrets-settle")), 1)
        self.put_key("local")                                   # or it is, with root's own key
        self.keeper = secrets_keeper.Keeper(self.grid)
        self.tick()
        self.assertEqual((self.grid.db.vault.state, len(self.grid.ran("secrets-settle"))), ("ready", 2))
        self.assertEqual(self.grid.ran("secrets-forget"), [])

    def test_the_note_stays_while_something_may_depend_on_that_key(self):
        self.put_key("local")
        self.put_key("host")
        self.grid.fail = "secrets-adopt"
        self.noted()
        self.tick()
        (self.run_dir / "host.key").unlink()
        for local in (True, False):                             # opened with root's own key, and locked
            if not local:
                (self.run_dir / "local.key").unlink()
            self.grid.db = self.open(unlock=False)
            self.keeper = secrets_keeper.Keeper(self.grid)
            self.tick()
            self.assertEqual(self.grid.db.vault.state, "ready" if local else "locked")
        self.grid.db.set_setting(vault.RING, None)              # damaged
        self.tick()
        self.assertEqual(self.grid.ran("secrets-settle"), [])

    def test_the_note_stays_while_the_key_is_here_or_an_upgrade_begins(self):
        self.noted(host=True)
        self.tick()
        self.noted()
        self.grid.at_status = lambda: setattr(self.grid, "is_frozen", True)
        self.tick()
        self.assertEqual(self.grid.ran("secrets-settle"), [])
        self.grid.at_status, self.grid.is_frozen = (lambda: None), False
        self.tick()
        self.assertEqual(len(self.grid.ran("secrets-settle")), 1)

    def test_starting_over_when_nothing_is_stored(self):
        """The key was made and lost before the first secret was entered."""
        self.put_key("host")
        self.grid.db.x("DELETE FROM providers")
        self.grid.db.x("DELETE FROM resources")
        self.tick()
        (self.run_dir / "host.key").unlink()
        self.grid.db = self.open()
        self.keeper = secrets_keeper.Keeper(self.grid)
        self.assertEqual((self.grid.db.vault.state, self.grid.db.vault.public()["unreadable"]), ("locked", []))
        asyncio.run(self.keeper.reset())
        self.assertEqual((self.grid.db.vault.state, len(self.grid.ran("secrets-forget"))), ("plain", 1))
        self.put_key("host")
        self.tick()
        self.assertEqual(self.grid.db.vault.state, "ready")

    def test_that_it_is_recorded_is_tried_again_without_hurry(self):
        """Nothing is in danger while it waits, so the log and root are left alone for a minute."""
        self.put_key("host")
        self.grid.fail = "secrets-adopt"
        self.assertTrue(self.tick())
        self.assertIsNone(self.grid.recorded)
        self.grid.fail = "secrets-status"                       # the env files are done: only this asks for it
        asked = len(self.grid.ran("secrets-status"))
        self.assertTrue(self.tick())
        self.assertEqual(len(self.grid.ran("secrets-status")), asked + 1)
        self.grid.fail = ""
        self.assertTrue(self.tick())
        self.assertIsNotNone(self.grid.recorded)

    def test_a_key_of_this_machine_that_cannot_be_opened_waits_for_the_copies(self):
        """It is on the disk and not in memory: only root knows of it."""
        self.put_key("host")
        folder = self.root / "data" / "update"
        folder.mkdir(parents=True)
        (folder / "previous.db").write_bytes(b"damaged " * 400)
        real = self.grid.run

        async def run(cmd, *args, **more):
            out = await real(cmd, *args, **more)
            return {**out, "store": "local"} if cmd == "secrets-status" else out
        self.grid.run = run
        self.assertFalse(self.tick())
        self.assertEqual(self.grid.ran("secrets-adopt"), [])
        (folder / "previous.db").unlink()
        self.tick()
        self.assertEqual(len(self.grid.ran("secrets-adopt")), 1)

    def test_an_upgrade_that_begins_while_root_is_asked(self):
        copy = self.root / "data" / "update" / "previous.db"
        copy.parent.mkdir(parents=True)
        self.fill_plain(copy)
        before = copy.read_bytes()
        self.put_key("local")
        self.put_key("host")
        self.grid.at_status = lambda: setattr(self.grid, "is_frozen", True)
        with mock.patch.object(self.grid.db.vault, "clean") as clean:
            self.assertFalse(self.tick())
        self.assertEqual((clean.call_count, copy.read_bytes(), self.grid.ran("secrets-adopt")), (0, before, []))
        self.grid.at_status = lambda: None
        self.grid.is_frozen = False
        self.tick()
        self.assertNotEqual(copy.read_bytes(), before)

    def test_an_upgrade_that_begins_before_root_records_the_key(self):
        self.put_key("host")
        self.tick()
        self.grid.recorded, self.keeper._adopted = None, None
        asked = len(self.grid.ran("secrets-adopt"))
        self.grid.at_status = lambda: setattr(self.grid, "is_frozen", True)
        self.assertFalse(self.tick())
        self.assertEqual(len(self.grid.ran("secrets-adopt")), asked)

    def scrubbing(self, *names) -> list[Path]:
        """Copies that are encrypted already, with a conversation in each that has a secret in it."""
        self.grid.guard = secret_guard.Guard(self.grid.db)
        folder = self.root / "data" / "update" / "replaced"
        folder.mkdir(parents=True)
        out = []
        for name in names:
            self.fill_plain(folder / name)
            conn = sqlite3.connect(folder / name)
            conn.execute("INSERT INTO messages(program_id, role, kind, content, created_at) VALUES(1, 'user', 'text', ?, 'x')", (self.values["key"],))
            conn.commit()
            conn.close()
            out.append(folder / name)
        self.put_key("host")
        self.assertTrue(self.tick())
        return out

    def test_a_copy_that_is_deleted_does_not_stop_the_others(self):
        first, second, third = self.scrubbing("grid.db", "grid.db.1", "grid.db.2")
        first.unlink()
        real = secret_guard.Scrubber.run

        async def run(scrubber, stop):
            if getattr(scrubber.db, "path", None) == second:
                second.unlink()                                 # while it is being worked on
            return await real(scrubber, stop)
        with mock.patch.object(secret_guard.Scrubber, "run", run):
            self.assertTrue(asyncio.run(self.keeper.scrub()))
        self.assertEqual(list(self.keeper._copies), [str(third)])
        self.assertFalse(first.exists() or second.exists())
        self.assert_nothing_plain()
        third.unlink()
        self.assertTrue(self.tick())
        self.assertEqual(self.keeper._copies, {})

    def test_a_copy_that_cannot_be_read_does_not_stop_the_others(self):
        first, second = self.scrubbing("grid.db", "grid.db.1")
        real = secret_guard.Scrubber.run

        async def run(scrubber, stop):
            if getattr(scrubber.db, "path", None) == first:
                raise sqlite3.OperationalError("disk I/O error")
            return await real(scrubber, stop)
        with mock.patch.object(secret_guard.Scrubber, "run", run):
            self.assertFalse(asyncio.run(self.keeper.scrub()))
        self.assertNotIn(self.values["key"].encode(), second.read_bytes())
        self.assertTrue(asyncio.run(self.keeper.scrub()))
        self.assert_nothing_plain()

    def test_during_an_upgrade_the_store_and_the_copies_stay(self):
        copy = self.root / "data" / "update" / "previous.db"
        copy.parent.mkdir(parents=True)
        self.fill_plain(copy)
        before = copy.read_bytes()
        self.put_key("local")
        self.put_key("host")
        self.grid.db.vault.unlock(may_change_store=False)
        self.grid.is_frozen = True
        ring = self.grid.db.get_setting(vault.RING)
        self.assertFalse(self.tick())
        self.assertEqual((copy.read_bytes(), self.grid.db.get_setting(vault.RING)), (before, ring))
        self.assertEqual(self.grid.ran("program-env") + self.grid.ran("secrets-adopt"), [])
        self.grid.is_frozen = False
        self.tick()
        self.assertNotEqual(copy.read_bytes(), before)
        self.assert_nothing_plain()

    def test_while_storage_works_on_the_database_it_waits(self):
        """Also with a large write-ahead file that is left. What programs need is there at once all the same."""
        self.grid.guard = secret_guard.Guard(self.grid.db)
        copy = self.root / "data" / "update" / "previous.db"
        copy.parent.mkdir(parents=True)
        self.fill_plain(copy)
        before = copy.read_bytes()
        self.put_key("host")
        for job, owed in ((object(), False), (None, True)):
            self.grid.storage = SimpleNamespace(job=job, owed=lambda owed=owed: owed, maintenance=lambda: "")
            with mock.patch.object(self.grid.db, "vacuum") as vacuum, mock.patch.object(self.grid.db, "checkpoint") as checkpoint:
                self.assertFalse(self.tick())
                self.assertFalse(asyncio.run(self.keeper.scrub()))
            self.assertEqual((vacuum.called, checkpoint.called, copy.read_bytes() == before), (False, False, True))
            self.assertEqual(self.grid.db.vault.state, "ready")
            self.assertIn("old", self.grid.env)
            self.assertEqual(self.grid.ran("secrets-adopt"), [])
        self.grid.storage.owed = lambda: False
        self.assertTrue(self.tick())
        self.assertTrue(asyncio.run(self.keeper.scrub()))
        self.assert_nothing_plain()

    def test_while_an_upgrade_waits_the_database_is_not_written_anew(self):
        """Both look for a moment in which no program works."""
        self.grid.guard = secret_guard.Guard(self.grid.db)
        self.grid.waits = "waiting"
        self.put_key("host")
        with mock.patch.object(self.grid.db, "vacuum") as vacuum:
            self.assertFalse(self.tick())
        self.assertFalse(vacuum.called)
        self.assertIn("old", self.grid.env)                     # but programs get what they need
        self.grid.waits = ""
        self.assertTrue(self.tick())
        self.assert_nothing_plain()

    def test_a_log_that_cannot_be_emptied_is_not_clean(self):
        self.grid.guard = secret_guard.Guard(self.grid.db)
        self.grid.db.x("INSERT INTO messages(program_id, role, kind, content, created_at) VALUES(1, 'user', 'text', ?, 'x')", (self.values["key"],))
        self.put_key("host")
        scrubber = secret_guard.Scrubber(self.grid.db, self.grid.guard)
        with mock.patch.object(self.grid.db, "checkpoint", return_value=False):
            self.tick()
            self.assertFalse(self.grid.db.vault.cleaned())
            self.assertFalse(asyncio.run(self.keeper.scrub()))
            self.assertFalse(scrubber.done())
        self.keeper._clean_at = self.keeper._copies_at = 0.0
        self.assertTrue(self.tick())
        self.assertTrue(asyncio.run(self.keeper.scrub()))
        self.assertTrue(self.grid.db.vault.cleaned() and scrubber.done())
        self.assert_nothing_plain()

    def test_a_copy_is_only_written_anew_when_a_text_in_it_has_changed(self):
        self.scrubbing("grid.db")
        with mock.patch.object(vault.Copy, "finish", autospec=True, side_effect=vault.Copy.finish) as finish:
            self.assertTrue(asyncio.run(self.keeper.scrub()))
            self.assertEqual(finish.call_count, 1)
            self.grid.db.x("INSERT INTO resources(program_id, name, kind, env) VALUES(1, 'more', 'api', ?)",
                           (self.grid.db.vault.seal_env({"MORE": secrets.token_hex(16)}),))
            self.assertTrue(asyncio.run(self.keeper.scrub()))   # looks through it again
            self.assertTrue(self.tick())
            self.assertEqual(finish.call_count, 1)
        self.assert_nothing_plain()

    def test_a_program_that_begins_while_a_copy_is_looked_through_is_not_held_up(self):
        self.scrubbing("grid.db")
        real = secret_guard.Scrubber.run

        async def run(scrubber, stop):
            done = await real(scrubber, stop)
            if isinstance(scrubber.db, vault.Copy):
                self.grid.busy = [{"id": 1}]
            return done
        with mock.patch.object(vault.Copy, "finish", autospec=True, side_effect=vault.Copy.finish) as finish:
            with mock.patch.object(secret_guard.Scrubber, "run", run):
                self.assertFalse(asyncio.run(self.keeper.scrub()))
            self.assertEqual(finish.call_count, 0)
            self.grid.busy = []
            self.keeper = secrets_keeper.Keeper(self.grid)      # also after a restart it is known that this is due
            self.assertTrue(self.tick())
            self.assertEqual(finish.call_count, 1)
        self.assertTrue(asyncio.run(self.keeper.scrub()))
        self.assert_nothing_plain()

    def test_what_storage_has_written_anew_only_needs_its_log_emptied(self):
        """Also after a restart in between, and when the file is too large for the server to do it itself."""
        self.grid.guard = secret_guard.Guard(self.grid.db)
        self.put_key("host")
        box = self.grid.db.vault
        with mock.patch.object(vault, "VACUUM_MAX_BYTES", 1):
            self.tick()
            self.assertFalse(box.cleaned())
            box.written_anew()
            self.assertFalse(box.cleaned())
            with mock.patch.object(self.grid.db, "checkpoint", return_value=False):
                self.assertFalse(box.clean())
            self.grid.db = self.open()
            self.keeper = secrets_keeper.Keeper(self.grid)
            self.tick()
            box = self.grid.db.vault
            self.assertTrue(box.cleaned())
            # What an older version has written since then needs all of it again.
            self.grid.db.set_setting(vault.CLEANED, None)
            box.written_anew()
            self.grid.db.x("UPDATE providers SET api_key=?", (secrets.token_hex(16),))
            box.unlock()
            self.assertFalse(box.clean())

    def test_a_copy_with_an_older_data_key_is_written_anew_too(self):
        copy, = self.scrubbing("grid.db")
        with contextlib.closing(sqlite3.connect(copy)) as conn:
            ring = json.loads(conn.execute("SELECT value FROM settings WHERE key=?", (vault.RING,)).fetchone()[0])
            conn.execute("UPDATE settings SET value=? WHERE key=?", (json.dumps({**ring, "dek_id": "0" * 16}), vault.RING))
            conn.execute("DELETE FROM settings WHERE key=?", (vault.CLEANED,))
            conn.commit()
        with mock.patch.object(vault.Copy, "finish", autospec=True, side_effect=vault.Copy.finish) as finish:
            self.assertTrue(self.tick())
            self.assertTrue(self.tick())
        self.assertEqual(finish.call_count, 1)

    def test_a_copy_that_is_too_large_does_not_put_off_the_database(self):
        self.scrubbing("grid.db")
        box = self.grid.db.vault
        box.loose_copies.add(str(next(iter(self.keeper._copies))))
        self.grid.db.set_setting(vault.CLEANED, None)
        self.grid.busy = [{"id": 1}]
        self.tick()
        self.assertFalse(box.cleaned())
        self.grid.busy = []
        self.tick()
        self.assertTrue(box.cleaned())

    def test_while_the_whole_database_is_copied_nothing_is_written(self):
        """A write would end the copying, which the user has asked for."""
        self.put_key("host")
        self.grid.storage = SimpleNamespace(job=object(), owed=lambda: False, maintenance=lambda: "copying")
        self.grid.db.before_write = lambda: self.fail("something was written")
        self.assertFalse(self.tick())
        self.assertFalse(asyncio.run(self.keeper.scrub()))
        self.assertEqual(self.grid.calls, [])
        self.grid.db.before_write = None
        # It can also begin while root records the key.
        self.grid.storage = SimpleNamespace(job=None, owed=lambda: False, maintenance=lambda: "")

        def begins():
            self.grid.storage = SimpleNamespace(job=object(), owed=lambda: False, maintenance=lambda: "copying")
            self.grid.db.before_write = lambda: self.fail("something was written")
        self.grid.at_adoption = begins
        self.assertFalse(self.tick())
        self.assertEqual(len(self.grid.ran("secrets-adopt")), 1)
        self.grid.at_adoption, self.grid.storage, self.grid.db.before_write = (lambda: None), None, None
        self.assertTrue(self.tick())

    def test_a_copy_that_appears_later_is_found(self):
        self.put_key("host")
        self.assertTrue(self.tick())
        folder = self.root / "data" / "update" / "replaced"
        folder.mkdir(parents=True)
        self.fill_plain(folder / "grid.db")
        self.assertTrue(self.tick())
        self.assert_nothing_plain()

    def test_roots_key_stays_while_a_copy_needs_it(self):
        self.put_key("local")
        self.tick()
        folder = self.root / "data" / "update"
        folder.mkdir(parents=True)
        (folder / "previous.db").write_bytes(b"damaged " * 400)
        self.put_key("host")
        self.assertFalse(self.tick())
        self.assertEqual(self.grid.ran("secrets-adopt"), [])

    def test_when_root_deletes_its_key_the_change_is_on_the_disk(self):
        """A commit that is only in the WAL can be gone after a power failure: the database file alone has to do."""
        self.put_key("local")
        self.tick()
        self.put_key("host")
        found = []

        def power_fails():
            folder = self.root / "after" / str(len(found))
            folder.mkdir(parents=True)
            shutil.copyfile(self.path, folder / "grid.db")      # without grid.db-wal
            keys = folder / "keys"
            keys.mkdir()
            shutil.copyfile(self.run_dir / "host.key", keys / "host.key")
            db = Database(folder / "grid.db")
            db.vault.keys = vault.KeyFolder(keys)
            db.vault.unlock()
            found.append((db.vault.state, self.read(db)))
            db.close()
        self.grid.at_adoption = power_fails
        self.tick()
        self.assertEqual(found, [("ready", self.values)])

    def test_a_restart_before_root_has_deleted_its_key(self):
        """The launcher can then come with another key, or with none: root's own one still opens everything."""
        self.put_key("local")
        self.tick()
        self.put_key("host")
        self.grid.fail = "secrets-adopt"
        self.assertFalse(self.tick())
        self.assertEqual(json.loads(self.grid.db.get_setting(vault.RING))["store"], "host")
        (self.run_dir / "host.key").unlink()
        box = self.open().vault
        self.assertEqual((box.state, box.store, self.read(box.db)), ("ready", "local", self.values))
        other = self.put_key("host")
        self.grid.db = self.open(unlock=False)
        self.keeper, self.grid.fail = secrets_keeper.Keeper(self.grid), ""
        self.tick()
        self.assertEqual(self.grid.ran("secrets-adopt")[-1], ("secrets-adopt", secretbox.key_id(other)))
        (self.run_dir / "local.key").unlink()
        self.assertTrue(self.tick())
        self.assertNotIn("local", json.loads(self.grid.db.get_setting(vault.RING)))
        box = self.open().vault
        self.assertEqual((box.state, box.store, self.read(box.db)), ("ready", "host", self.values))

    def test_a_cut_between_root_and_the_database(self):
        self.put_key("local")
        self.tick()
        self.put_key("host")
        with mock.patch.object(self.grid.db.vault, "root_is_done", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.tick()
        (self.run_dir / "local.key").unlink()
        self.assertTrue(self.tick())                            # asks root once more, which changes nothing
        self.assertNotIn("local", json.loads(self.grid.db.get_setting(vault.RING)))
        asked = len(self.grid.ran("secrets-adopt"))
        self.assertTrue(self.tick())
        self.assertEqual(len(self.grid.ran("secrets-adopt")), asked)

    def test_another_key_opens_nothing_once_root_has_deleted_its_own(self):
        self.put_key("local")
        self.tick()
        host = self.put_key("host")
        self.tick()
        (self.run_dir / "local.key").unlink()
        ring = self.grid.db.get_setting(vault.RING)
        self.put_key("host")
        box = self.open().vault
        self.assertEqual((box.state, box.db.get_setting(vault.RING)), ("locked", ring))
        self.put_key("host", host)
        box.unlock()
        self.assertEqual(box.state, "ready")

    def test_a_copy_that_could_not_be_compacted_is_tried_again(self):
        copy = self.root / "data" / "update" / "previous.db"
        copy.parent.mkdir(parents=True)
        self.fill_plain(copy)
        self.put_key("local")
        self.put_key("host")
        with mock.patch.object(vault.Copy, "finish", side_effect=sqlite3.OperationalError("disk is full")):
            self.tick()
        self.assertEqual(len(self.grid.ran("secrets-adopt")), 1)        # the secrets in it are encrypted
        self.assertIs(self.grid.db.vault.public()["compacted"], False)
        with mock.patch.object(vault, "VACUUM_MAX_BYTES", 10):
            self.keeper._clean_at = self.keeper._copies_at = 0.0
            self.tick()
            self.assertIs(self.grid.db.vault.public()["compacted"], False)
        self.keeper._clean_at = self.keeper._copies_at = 0.0
        self.tick()
        self.assertIs(self.grid.db.vault.public()["compacted"], True)
        self.assert_nothing_plain()

    def test_root_keeps_its_key_while_the_change_cannot_be_written_out(self):
        self.put_key("local")
        self.tick()
        self.put_key("host")
        with mock.patch.object(self.grid.db, "checkpoint", return_value=False):
            self.assertFalse(self.tick())
        self.assertEqual(self.grid.ran("secrets-adopt"), [])
        self.tick()
        self.assertEqual(len(self.grid.ran("secrets-adopt")), 1)

    def test_a_reader_makes_the_checkpoint_fail(self):
        self.put_key("local")
        self.tick()
        reader = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM settings").fetchone()
        self.grid.db.set_setting("x", "y")
        self.assertFalse(self.grid.db.checkpoint())
        reader.execute("COMMIT")
        self.assertTrue(self.grid.db.checkpoint())

    def test_what_was_written_while_locked_is_written_again(self):
        self.put_key("local")
        self.tick()
        self.assertIn(self.values["variable"], self.grid.env["old"])
        key = (self.run_dir / "local.key").read_text()
        (self.run_dir / "local.key").unlink()
        self.grid.db.vault._set("locked", "x")
        program = self.grid.db.one("SELECT id, slug FROM programs")
        asyncio.run(api_resources.sync_program_env(self.grid, program))
        self.assertEqual((self.grid.env["old"], self.grid.env_dirty), ("EMPTY=\n", set()))
        self.assertEqual(self.grid.db.get_setting(vault.BEHIND), "1")           # also after a restart of the server
        (self.run_dir / "local.key").write_text(key)
        self.keeper = secrets_keeper.Keeper(self.grid)
        self.tick()
        self.assertIn(self.values["variable"], self.grid.env["old"])
        self.assertIsNone(self.grid.db.get_setting(vault.BEHIND))

    def test_a_database_that_cannot_be_compacted_is_no_reason_to_hurry(self):
        self.put_key("host")
        with mock.patch.object(vault, "VACUUM_MAX_BYTES", 10), mock.patch.object(vault.log, "warning") as warning:
            self.assertTrue(self.tick())
            self.assertTrue(self.tick())
            self.assertEqual(warning.call_count, 1)
            self.assertIs(self.grid.db.vault.public()["compacted"], False)
            self.keeper._clean_at = self.keeper._copies_at = 0.0
        self.tick()
        self.assertIs(self.grid.db.vault.public()["compacted"], True)
        self.assert_nothing_plain()

    def test_large_files_are_written_when_no_program_works(self):
        copy = self.root / "data" / "update" / "previous.db"
        copy.parent.mkdir(parents=True)
        self.fill_plain(copy)
        before = copy.read_bytes()
        self.grid.busy = [{"id": 1}]
        self.put_key("host")
        self.put_key("local")
        self.assertFalse(self.tick())
        self.assertEqual((copy.read_bytes(), self.grid.ran("secrets-adopt")), (before, []))
        self.assertFalse(self.grid.db.vault.cleaned())
        self.keeper._busy_since -= secrets_keeper.BUSY_SECONDS      # not for ever
        self.tick()
        self.assertTrue(self.grid.db.vault.cleaned())
        self.assertEqual(len(self.grid.ran("secrets-adopt")), 1)
        self.assert_nothing_plain()

    def test_giving_up_asks_root_first(self):
        self.put_key("local")
        self.tick()
        (self.run_dir / "local.key").unlink()
        self.grid.db.vault._set("locked", "x")
        before = self.grid.db.raw("SELECT * FROM providers")
        self.grid.fail = "secrets-forget"
        with self.assertRaises(GridctlError):
            asyncio.run(self.keeper.reset())
        self.assertEqual(self.grid.db.raw("SELECT * FROM providers"), before)
        self.grid.fail = ""
        asyncio.run(self.keeper.reset())
        self.assertEqual(self.grid.db.one("SELECT api_key FROM providers")["api_key"], "")


class WriteTests(VaultCase):
    def test_a_resource_is_stored_encrypted_and_kept_while_locked(self):
        self.put_key("local")
        db = self.open()
        ctx = mock.Mock(db=db)
        value, second = made_up(), made_up()
        new = api_resources._seal_items(ctx, api_resources._parse_items(
            [{"name": "a", "kind": "url", "location": "https://a.example.test", "env": {"A": value, "B": second}}], []))
        self.assertNotIn(value, new[0]["stored"][0])
        db.x("INSERT INTO resources(program_id, name, kind, env) VALUES(1, 'a', 'url', ?)", (new[0]["stored"][0],))
        (self.run_dir / "local.key").unlink()
        db.vault._set("locked", "x")
        rows = db.q("SELECT * FROM resources")
        self.assertEqual(api_resources.env_file_text(api_resources._env_of(rows)), "")      # never a token in a program
        # One variable is removed, the other one kept without its value being known.
        kept = api_resources._seal_items(ctx, api_resources._parse_items([{"name": "a", "kind": "url", "env": {"B": ""}}], rows))
        db.x("UPDATE resources SET env=?", (kept[0]["stored"][0],))
        db.vault.keys = vault.KeyFolder(self.run_dir)
        self.assertEqual(list(json.loads(db.raw("SELECT env FROM resources")[0]["env"])), ["B"])

    def test_what_does_not_change_is_stored_as_it_was(self):
        self.put_key("local")
        db = self.open()
        first = db.vault.seal_env({"A": self.values["key"], "B": self.values["token"]})
        db.x("INSERT INTO resources(program_id, name, kind, env) VALUES(1, 'a', 'url', ?)", (first,))
        self.assertEqual(db.vault.seal_env({"A": self.values["key"], "B": self.values["token"]}), first)
        second = json.loads(db.vault.seal_env({"A": self.values["key"], "B": self.values["header"], "C": self.values["key"]}))
        self.assertEqual(second["A"], json.loads(first)["A"])
        self.assertNotEqual(second["B"], json.loads(first)["B"])
        self.assertNotEqual(second["C"], second["A"])           # another purpose
        for token in second.values():
            self.assertTrue(secretbox.is_token(token))

    def test_our_own_tokens_are_not_accepted_as_values(self):
        token = secretbox.seal(secretbox.new_key(), "x", "resource.env:A")
        with self.assertRaises(api_resources.ApiError):
            api_resources._clean_env({"A": token}, {})
        with self.assertRaises(api_resources.ApiError):
            api_resources._mcp_headers({"A": token}, {}, True)


if __name__ == "__main__":
    unittest.main()
