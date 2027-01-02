"""The root half of the stored secrets: the key commands of vm/gridctl, and env files that live in memory. systemd-creds
is played by a function; nothing here touches a real keystore."""

from __future__ import annotations

import io
import json
import os
import secrets
import stat
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from cybertron import gridctl as client
from cybertron import secretbox
from cybertron.team_messages import secrets_file
from cybertron_common import paths
from cybertron_programd import config as programd_config
from test_vm_gridctl import GRIDCTL, REPO, GridctlCase, load_module


class FakeCreds:
    """``systemd-creds`` with the host key of one machine."""

    def __init__(self):
        self.machine, self.works, self.calls = secrets.token_hex(4), True, []

    def __call__(self, cmd, check=True, input_text=None, timeout=120):
        self.calls.append((list(cmd), input_text))
        if cmd[0] != "systemd-creds":
            return 0, "", ""
        if not self.works:
            return 1, "", "Failed to determine local credential key"
        source = input_text if cmd[-2] == "-" else Path(cmd[-2]).read_text()
        if "encrypt" in cmd:
            return 0, "sealed:%s:%s\n" % (self.machine, source[::-1]), ""
        _, machine, body = source.strip().split(":")
        return (0, body[::-1], "") if machine == self.machine else (1, "", "Failed to decrypt: wrong key")


class KeyCase(GridctlCase):
    def setUp(self):
        super().setUp()
        self.ctl = load_module(self.root)
        self.creds = FakeCreds()
        self.ctl.run = self.creds
        self.etc, self.run = self.root / "etc/cybertron/secrets", self.root / "run/cybertron-secrets"

    def call(self, *args, stdin: bytes = b""):
        with mock.patch.object(sys, "stdin", mock.Mock(buffer=io.BytesIO(stdin))):
            return self.ctl.dispatch(args[0], list(args[1:]))

    def refused(self, *args, stdin: bytes = b"") -> str:
        with self.assertRaises(self.ctl.GridError) as caught:
            self.call(*args, stdin=stdin)
        return str(caught.exception)

    def local(self) -> str:
        return (self.run / "local.key").read_text().strip()


class LocalKeyTests(KeyCase):
    def test_a_key_is_made_once_and_is_never_on_the_disk(self):
        made = self.call("secrets-load")
        key = self.local()
        self.assertRegex(key, r"\A[0-9a-f]{64}\Z")
        self.assertEqual(made, {"ok": True, "store": "local", "key_id": secretbox.key_id(bytes.fromhex(key))})
        self.assertNotIn(key, (self.etc / "local.cred").read_text())
        self.assertEqual([stat.S_IMODE(p.stat().st_mode) for p in (self.etc, self.etc / "local.cred", self.run, self.run / "local.key")],
                         [0o700, 0o600, 0o750, 0o640])
        for cmd, _ in self.creds.calls:
            self.assertNotIn(key, " ".join(cmd))
        sealed = (self.etc / "local.cred").read_bytes()
        (self.run / "local.key").unlink()                       # the machine was restarted
        self.assertEqual(self.call("secrets-load"), made)
        self.assertEqual((self.local(), (self.etc / "local.cred").read_bytes()), (key, sealed))

    def test_a_key_that_cannot_be_opened_is_kept_and_no_other_is_made(self):
        self.call("secrets-load")
        sealed = (self.etc / "local.cred").read_bytes()
        (self.run / "local.key").unlink()
        self.creds.machine = "other"                            # the disk in another machine
        self.assertIn("left as it is", self.refused("secrets-load"))
        self.assertEqual((self.etc / "local.cred").read_bytes(), sealed)
        self.assertFalse((self.run / "local.key").exists())

    def test_without_systemd_creds_there_is_no_key_and_no_file(self):
        self.creds.works = False
        self.assertIn("none was made", self.refused("secrets-load"))
        self.assertEqual([p.name for p in self.run.iterdir()], [".lock"])
        self.assertFalse(self.etc.exists())

    def test_the_server_starts_without_it(self):
        unit = (REPO / "vm/systemd/cybertron.service").read_text()
        self.assertIn("\nExecStartPre=-+/opt/cybertron/vm/gridctl secrets-load\n", unit)
        self.assertNotIn("secrets-load", self.ctl.MUTATING)     # would wait for the big lock


class HostKeyTests(KeyCase):
    def setUp(self):
        super().setUp()
        self.key = secrets.token_hex(32)
        self.id = secretbox.key_id(bytes.fromhex(self.key))

    def deliver(self, key=None) -> dict:
        return self.call("secrets-key", stdin=(key or self.key).encode() + b"\n")

    def test_taking_over_from_the_local_key(self):
        self.call("secrets-load")
        self.assertEqual(self.deliver(), {"ok": True, "key_id": self.id})
        self.assertEqual(stat.S_IMODE((self.run / "host.key").stat().st_mode), 0o640)
        self.assertTrue((self.etc / "local.cred").exists())     # until the server says so
        status = self.call("secrets-status")
        self.assertEqual((status["store"], status["key_id"], status["local"], status["host"]), ("local", None, True, True))
        for _ in range(2):
            self.assertEqual(self.call("secrets-adopt", self.id), {"ok": True, "store": "host", "key_id": self.id})
            self.assertEqual(json.loads((self.etc / "store.json").read_text()), {"store": "host", "key_id": self.id})
            self.assertFalse((self.etc / "local.cred").exists() or (self.run / "local.key").exists())
        (self.run / "host.key").unlink()                        # the machine was restarted: nothing is made
        self.assertEqual(self.call("secrets-load")["store"], "host")
        self.assertEqual([p.name for p in self.run.iterdir()], [".lock"])
        status = self.call("secrets-status")
        self.assertEqual((status["store"], status["key_id"], status["local"], status["host"]), ("host", self.id, False, False))

    def test_what_windows_sends_is_understood_and_nothing_else(self):
        for text in (b"\xef\xbb\xbf" + self.key.encode() + b"\r\n", b"  " + self.key.encode() + b"  \n\n"):
            self.assertEqual(self.call("secrets-key", stdin=text)["key_id"], self.id)
        before = (self.run / "host.key").read_text()
        for text in (b"", b"\n", self.key.encode()[:-1], self.key.encode() + b"0", self.key.upper().encode() + b"g",
                     self.key.encode() + b"\n" + self.key.encode(), b"\xff\xfe" + self.key.encode("utf-16-le")):
            message = self.refused("secrets-key", stdin=text)
            self.assertNotIn(self.key[:16], message)
            self.assertEqual((self.run / "host.key").read_text(), before)

    def test_another_key_than_the_recorded_one_is_refused(self):
        self.call("secrets-load")
        self.deliver()
        self.call("secrets-adopt", self.id)
        self.assertIn("another key", self.refused("secrets-key", stdin=secrets.token_hex(32).encode()))
        self.assertEqual((self.run / "host.key").read_text().strip(), self.key)
        self.assertIn("another key", self.refused("secrets-adopt", "0" * 16))

    def test_of_two_launchers_the_first_one_counts(self):
        self.call("secrets-load")
        self.assertIsNone(self.call("secrets-status")["host_id"])
        self.deliver()
        self.assertIn("already", self.refused("secrets-key", stdin=secrets.token_hex(32).encode()))
        self.assertEqual((self.run / "host.key").read_text().strip(), self.key)
        self.assertEqual(self.call("secrets-status")["host_id"], self.id)
        self.assertTrue(self.deliver()["ok"])                   # the same one is no other one

    def test_adopting_needs_the_key_to_be_here(self):
        self.call("secrets-load")
        self.assertIn("not here", self.refused("secrets-adopt", self.id))
        self.deliver(secrets.token_hex(32))
        self.assertIn("not here", self.refused("secrets-adopt", self.id))
        self.assertTrue((self.etc / "local.cred").exists())
        for bad in ("", "x", "../../x", self.id + "0", self.id.upper() + " "):
            with self.assertRaises(self.ctl.UsageError):
                self.call("secrets-adopt", bad)

    def test_an_interrupted_change_is_finished_at_the_next_start(self):
        self.call("secrets-load")
        self.deliver()
        with mock.patch.object(self.ctl, "remove_file", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.call("secrets-adopt", self.id)
        self.assertTrue((self.etc / "local.cred").exists())
        self.call("secrets-load")
        self.assertFalse((self.etc / "local.cred").exists() or (self.run / "local.key").exists())

    def test_a_damaged_record_makes_no_key(self):
        self.etc.mkdir()
        for text in ("", "{}", "[]", '{"store":"host"}', '{"store":"host","key_id":"zz"}'):
            (self.etc / "store.json").write_text(text)
            self.assertEqual(self.call("secrets-load")["store"], "unknown")
            self.assertIn("damaged", self.refused("secrets-key", stdin=self.key.encode()))
            self.assertEqual(self.call("secrets-status")["store"], "unknown")
            self.assertFalse((self.etc / "local.cred").exists() or (self.run / "local.key").exists())

    def test_starting_over(self):
        self.call("secrets-load")
        old = self.local()
        self.deliver()
        self.assertEqual(sorted(p.name for p in self.etc.iterdir()), ["local.cred", "pending.json"])
        self.call("secrets-adopt", self.id)
        self.assertEqual(self.call("secrets-forget")["store"], "local")
        self.assertNotEqual(self.local(), old)
        self.assertEqual(sorted(p.name for p in self.etc.iterdir()), ["local.cred"])
        self.assertFalse((self.run / "host.key").exists())
        self.assertTrue(self.deliver(secrets.token_hex(32))["ok"])      # any key can come now

    def test_starting_over_where_only_the_keystore_has_a_key(self):
        self.creds.works = False
        self.refused("secrets-load")
        self.deliver()
        self.call("secrets-adopt", self.id)
        self.assertEqual(self.call("secrets-forget"), {"ok": True, "store": "host", "key_id": self.id})
        self.assertEqual((self.run / "host.key").read_text().strip(), self.key)     # the server starts over with it
        status = self.call("secrets-status")
        self.assertEqual((status["store"], status["key_id"], status["pending_id"], status["host_id"]), ("none", None, self.id, self.id))
        self.assertEqual(sorted(p.name for p in self.etc.iterdir()), ["pending.json"])
        self.assertEqual(self.call("secrets-adopt", self.id)["store"], "host")

    def test_starting_over_when_every_key_is_lost(self):
        for how in ("recorded", "noted", "damaged"):
            with self.subTest(how):
                self.creds.works = False
                self.deliver()
                if how != "noted":
                    self.call("secrets-adopt", self.id)
                if how == "damaged":
                    (self.etc / "store.json").write_text("{}")
                (self.run / "host.key").unlink()                # a restart, and the keystore does not have it any more
                other = secrets.token_hex(32)
                self.refused("secrets-key", stdin=other.encode())
                self.assertEqual(self.call("secrets-forget"), {"ok": True, "store": "none", "key_id": None})
                self.assertEqual(list(self.etc.iterdir()), [])
                self.assertTrue(self.deliver(other)["ok"])      # a launcher can bring a new one
                self.call("secrets-forget")
                (self.run / "host.key").unlink()
                self.call("secrets-forget")

    def test_the_note_goes_when_nothing_depends_on_it(self):
        self.creds.works = False
        self.deliver()
        self.assertEqual(self.call("secrets-settle"), {"ok": True})
        self.assertEqual(self.call("secrets-status")["pending_id"], self.id)    # the key is here, so it may be in use
        (self.run / "host.key").unlink()
        self.call("secrets-settle")
        self.assertIsNone(self.call("secrets-status")["pending_id"])
        self.deliver()
        self.call("secrets-adopt", self.id)
        (self.run / "host.key").unlink()
        self.call("secrets-settle")                             # never what is recorded
        self.assertEqual(self.call("secrets-status")["key_id"], self.id)

    def test_no_key_of_this_machine_beside_one_that_is_in_use(self):
        """systemd-creds works again after the restart: a key made then would open nothing, and look as if it did."""
        self.creds.works = False
        self.deliver()
        (self.run / "host.key").unlink()
        self.creds.works = True
        self.assertEqual(self.call("secrets-load"), {"ok": True, "store": "none", "key_id": None})
        self.assertFalse((self.etc / "local.cred").exists() or (self.run / "local.key").exists())
        self.assertIs(self.call("secrets-status")["replaceable"], False)
        self.assertIn("another key", self.refused("secrets-key", stdin=secrets.token_hex(32).encode()))

    def test_a_key_of_this_machine_that_can_be_opened_again(self):
        """It could not when the other one came, so it does not open what was encrypted with that."""
        self.call("secrets-load")
        (self.run / "local.key").unlink()
        self.creds.works = False
        self.deliver()
        (self.run / "host.key").unlink()
        self.creds.works = True
        self.assertEqual(self.call("secrets-load")["store"], "local")
        self.assertIs(self.call("secrets-status")["replaceable"], False)
        self.assertIn("another key", self.refused("secrets-key", stdin=secrets.token_hex(32).encode()))
        self.assertTrue(self.deliver()["ok"])

    def test_starting_over_with_a_key_of_this_machine_that_cannot_be_opened(self):
        self.call("secrets-load")
        (self.run / "local.key").unlink()
        self.creds.works = False
        self.deliver()
        self.assertEqual(self.call("secrets-forget")["store"], "host")
        self.assertEqual(sorted(p.name for p in self.etc.iterdir()), ["pending.json"])

    def test_a_key_that_is_not_recorded_yet_is_remembered(self):
        """No key of this machine: the server encrypts with the one of the keystore at once, and then the power fails."""
        self.creds.works = False
        self.refused("secrets-load")
        self.assertIsNone(self.call("secrets-status")["pending_id"])
        with mock.patch.object(self.ctl, "put_run_key", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.deliver()
        self.assertEqual(self.call("secrets-status")["pending_id"], self.id)        # it was written down before
        self.assertEqual(stat.S_IMODE((self.etc / "pending.json").stat().st_mode), 0o600)
        self.assertNotIn(self.key, (self.etc / "pending.json").read_text())
        self.call("secrets-load")
        self.assertIn("another key", self.refused("secrets-key", stdin=secrets.token_hex(32).encode()))
        self.assertFalse((self.run / "host.key").exists())
        self.assertTrue(self.deliver()["ok"])
        self.assertEqual(self.call("secrets-adopt", self.id)["store"], "host")
        self.assertEqual(sorted(p.name for p in self.etc.iterdir()), ["store.json"])
        self.assertIsNone(self.call("secrets-status")["pending_id"])

    def test_with_a_key_of_this_machine_another_one_can_still_come(self):
        self.call("secrets-load")
        self.deliver()
        (self.run / "host.key").unlink()
        self.call("secrets-load")
        self.assertIs(self.call("secrets-status")["replaceable"], True)
        other = secrets.token_hex(32)
        self.assertTrue(self.deliver(other)["ok"])
        self.assertEqual(self.call("secrets-status")["pending_id"], secretbox.key_id(bytes.fromhex(other)))

    def test_a_damaged_note_about_a_key_counts_as_none(self):
        self.creds.works = False
        self.etc.mkdir()
        for text in ("", "[]", "{}", '{"key_id":"zz"}', '{"key_id":7}'):
            (self.etc / "pending.json").write_text(text)
            self.assertIsNone(self.call("secrets-status")["pending_id"])
        self.assertTrue(self.deliver()["ok"])

    def test_during_an_upgrade_only_the_delivery_works(self):
        self.call("secrets-load")
        (self.root / "var/lib/cybertron-update").mkdir(parents=True)
        (self.root / "var/lib/cybertron-update/in-progress.json").write_text('{"state": "checking"}')
        self.assertTrue(self.deliver()["ok"])
        for command in (("secrets-adopt", self.id), ("secrets-settle",), ("secrets-forget",), ("program-env", "scout")):
            self.assertIn("upgrade", self.refused(*command))
        self.assertTrue(self.call("secrets-load")["ok"])

    def test_the_server_knows_the_same_commands(self):
        for name in ("secrets-status", "secrets-adopt", "secrets-settle", "secrets-forget"):
            self.assertIn(name, client.COMMANDS)
            self.assertIn("  %s " % name, self.ctl.USAGE)
        self.assertNotIn("secrets-key", client.COMMANDS)        # only the launcher, as root
        self.assertIsNotNone(client._ARG_RE.fullmatch(self.id))

    def test_a_real_process_never_shows_the_key(self):
        done = subprocess.run([sys.executable, str(GRIDCTL), "secrets-key"], input=self.key, capture_output=True, text=True, timeout=60,
                              env={**os.environ, "DRY_RUN": "1", "GRIDCTL_ROOT": str(self.root)})
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertNotIn(self.key, done.stdout + done.stderr)


class EnvFileTests(KeyCase):
    def setUp(self):
        super().setUp()
        self.ok("program-create", "scout", "10")
        self.old, self.new = self.root / "etc/cybertron/programs/scout.env", self.root / "run/cybertron-env/scout.env"

    def place(self) -> str:
        return self.call("secrets-status")["env"]["scout"]

    def test_from_the_disk_into_memory(self):
        self.assertEqual(self.place(), "none")
        self.old.write_text("TOKEN=old\n")                      # from a version before
        self.assertEqual(self.place(), "etc")
        self.ok("program-env", "scout", stdin="TOKEN=new\n")
        self.assertEqual((self.new.read_text(), self.old.read_text()), ("TOKEN=new\n", ""))
        self.assertEqual([stat.S_IMODE(p.stat().st_mode) for p in (self.new.parent, self.new)], [0o711, 0o640])
        self.assertEqual(self.place(), "run")
        self.new.unlink()                                       # the machine was restarted
        self.assertEqual(self.place(), "none")
        self.ok("program-env", "scout", stdin="TOKEN=new\n")
        self.ok("program-delete", "scout")
        self.assertFalse(self.new.exists() or self.old.exists())

    def test_a_planted_link_is_not_followed(self):
        victim = self.root / "victim"
        victim.mkdir(mode=0o700)
        self.new.parent.parent.mkdir(exist_ok=True)
        self.new.parent.symlink_to(victim)
        self.ok("program-env", "scout", stdin="TOKEN=new\n")
        self.assertEqual(list(victim.iterdir()), [])
        self.assertFalse(self.new.parent.is_symlink())

    def test_a_program_reads_the_new_place_as_soon_as_it_is_there(self):
        self.old.write_text("TOKEN=old\n")
        with mock.patch.object(paths, "PROGRAMS_ETC_DIR", self.old.parent), mock.patch.object(paths, "RUN_DIR", self.root / "run/cybertron"), \
                mock.patch.dict(os.environ, {"CYBERTRON_PROGRAM_ENV_FILE": ""}):
            cfg = programd_config.load_config("scout", home=str(self.root))
        self.assertEqual(cfg.program_env_vars(), {"TOKEN": "old"})
        self.ok("program-env", "scout", stdin="TOKEN=new\n")
        self.assertEqual(cfg.program_env_vars(), {"TOKEN": "new"})
        self.ok("program-env", "scout", stdin="")               # taken away: the old file must not come back
        self.old.write_text("TOKEN=old\n")
        self.assertEqual(cfg.program_env_vars(), {})

    def test_both_places_count_as_the_file_with_the_secrets(self):
        for path in ("/etc/cybertron/programs/scout.env", "/run/cybertron-env/scout.env", "/run/../run/cybertron-env//scout.env"):
            self.assertTrue(secrets_file("scout", path), path)
        self.assertFalse(secrets_file("scout", "/home/program-scout/notes.env"))

    def test_uninstalling_removes_everything(self):
        text = (REPO / "vm/provision.sh").read_text()
        line = next(one for one in text.splitlines() if one.strip().startswith('rm -rf "$ETC_DIR" "$DATA_DIR"'))
        self.assertLessEqual({"/run/cybertron", "/run/cybertron-env", "/run/cybertron-secrets"}, set(line.split()))


if __name__ == "__main__":
    unittest.main()
