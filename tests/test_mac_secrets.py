"""mac/cybertron and the key of the stored secrets. The keychain is a folder and a script, the VM another one: nothing
here calls /usr/bin/security."""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

from cybertron import secretbox
from test_mac_scripts import CLI, SYSTEM_BASH, cli_text, function_body

# What of /usr/bin/security the launcher uses. Items are files named after their account. Its arguments are written
# down, so that a test can look for a key in them.
FAKE_SECURITY = textwrap.dedent("""\
    #!/bin/bash
    echo "security $*" >> "$STUB_LOG"
    [ -z "${STUB_LOCKED:-}" ] || exit 36
    service() { while [ $# -gt 0 ]; do [ "$1" = -s ] && printf '%s' "$2"; shift; done; }
    account() { while [ $# -gt 0 ]; do [ "$1" = -a ] && printf '%s' "$2"; shift; done; }
    case "$1" in
        -i)
            read -r line
            [ -z "${STUB_FULL:-}" ] || exit 1
            eval "set -- $line"
            [ "$1" = add-generic-password ] || exit 2
            file="$STUB_CHAIN/$(service "$@") $(account "$@")"
            while [ $# -gt 0 ]; do [ "$1" = -w ] && printf '%s\\n' "$2" > "$file"; shift; done ;;
        find-generic-password) cat "$STUB_CHAIN/$(service "$@") $(account "$@")" 2>/dev/null || exit 44 ;;
        delete-generic-password) rm "$STUB_CHAIN/$(service "$@") $(account "$@")" 2>/dev/null || exit 44 ;;
        *) exit 2 ;;
    esac
""")
FAKE_LIMACTL = textwrap.dedent("""\
    #!/bin/bash
    echo "limactl $*" >> "$STUB_LOG"
    case "$*" in
        --version) echo "limactl version 2.3.0" ;;
        list*Status*) echo "${STUB_STATE:-Running}" ;;
        *secrets-status) [ -f "$STUB_STATUS" ] || exit 1; cat "$STUB_STATUS" ;;
        *secrets-key) [ -z "${STUB_REFUSE:-}" ] || exit 1; cat >> "$STUB_DELIVERED" ;;
    esac
    exit 0
""")


@unittest.skipUnless(shutil.which("plutil") and SYSTEM_BASH and os.path.exists(SYSTEM_BASH), "needs macOS")
class KeyTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.chain, self.bin = self.root / "chain", self.root / "bin"
        self.ct_home = self.root / "home" / ".cybertron-test"
        for path in (self.chain, self.bin, self.ct_home / "lima" / "cybertron"):
            path.mkdir(parents=True)
        for name, text in (("security", FAKE_SECURITY), ("limactl", FAKE_LIMACTL)):
            (self.bin / name).write_text(text)
            (self.bin / name).chmod(0o755)
        (self.ct_home / "lima" / "cybertron" / "lima.yaml").write_text("# Cybertron grid VM (stub)\n")
        (self.ct_home / "config").write_text("PORT=7717\nLIMACTL=%s\nVERSION=0.0.0\nINSTALLED_AT=x\n" % (self.bin / "limactl"))
        self.log, self.delivered, self.status = self.root / "log", self.root / "delivered", self.root / "status"
        self.id_file = self.ct_home / "keychain-id"
        self.grid("local")

    def grid(self, store: str, key_id: str | None = None, host: bool = False, env: dict | None = None) -> None:
        self.status.write_text(json.dumps({"ok": True, "store": store, "key_id": key_id, "host": host, "local": store == "local",
                                           "env": env or {}}, sort_keys=True) + "\n")

    def run_script(self, script: str, *options: str, **extra: str) -> subprocess.CompletedProcess:
        env = {"HOME": str(self.ct_home.parent), "PATH": "%s:/usr/bin:/bin:/usr/sbin:/sbin" % self.bin, "CLI": str(CLI),
               "CYBERTRON_HOME": str(self.ct_home), "CYBERTRON_NO_OPEN": "1", "CYBERTRON_LIMA_FALLBACKS": "",
               "CYBERTRON_SECURITY": str(self.bin / "security"), "STUB_LOG": str(self.log), "STUB_CHAIN": str(self.chain),
               "STUB_STATUS": str(self.status), "STUB_DELIVERED": str(self.delivered), **extra}
        return subprocess.run([SYSTEM_BASH, *options, "-c", 'source "$CLI"; LIMACTL="$(cfg_get LIMACTL)"; ' + script], env=env,
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)

    def give(self, **extra: str) -> str:
        done = self.run_script("( give_key )", **extra)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout + done.stderr

    def items(self) -> dict[str, str]:
        return {path.name.split(" ")[1]: path.read_text().strip() for path in self.chain.iterdir()}

    def got(self) -> list[str]:
        return self.delivered.read_text().split() if self.delivered.exists() else []

    def put_item(self) -> tuple[str, str]:
        key = secrets.token_hex(32)
        number = secretbox.key_id(bytes.fromhex(key))
        (self.chain / ("io.github.mrlazerus.cybertron.secrets.cybertron-test " + number)).write_text(key + "\n")
        return number, key

    def test_the_first_time_a_key_is_made_kept_and_handed_over(self):
        said = self.give()
        (number, key), = self.items().items()
        self.assertRegex(key, r"\A[0-9a-f]{64}\Z")
        self.assertEqual(number, secretbox.key_id(bytes.fromhex(key)))
        self.assertEqual((self.got(), self.id_file.read_text().strip()), ([key], number))
        self.give()                                             # the next start: the same one
        self.assertEqual((self.got(), len(self.items())), ([key, key], 1))
        # Nobody else sees it: no argument, no output, no file of ours.
        self.assertNotIn(key, self.log.read_text() + said)
        for path in self.ct_home.rglob("*"):
            if path.is_file():
                self.assertNotIn(key, path.read_text())

    def test_not_in_a_trace_either(self):
        done = self.run_script("( give_key )", "-x")
        key, = self.items().values()
        self.assertEqual(self.got(), [key])
        self.assertNotIn(key, done.stdout + done.stderr)

    def test_the_key_id_agrees_with_the_server(self):
        done = self.run_script("key_id_of 000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f")
        self.assertEqual(done.stdout.strip(), "d1528c4eb75913e8")
        for _ in range(5):
            key = secrets.token_hex(32)
            self.assertEqual(self.run_script("key_id_of " + key).stdout.strip(), secretbox.key_id(bytes.fromhex(key)))

    def test_a_grid_that_has_the_key_is_left_alone(self):
        self.grid("host", "0" * 16, host=True)
        self.assertEqual(self.give(), "")
        self.assertNotIn("security", self.log.read_text())
        self.status.unlink()                                    # an older grid does not know the command
        self.assertEqual(self.give(), "")
        self.assertNotIn("security", self.log.read_text())

    def test_only_the_recorded_key_is_handed_over(self):
        self.put_item()
        number, key = self.put_item()
        self.grid("host", number)
        self.give()
        self.assertEqual((self.got(), self.id_file.read_text().strip()), ([key], number))

    def test_a_missing_key_is_never_replaced(self):
        self.put_item()
        self.grid("host", "0123456789abcdef")
        self.assertIn("stay locked", self.give())
        self.assertEqual((self.got(), len(self.items()), self.id_file.exists()), ([], 1, False))

    def pending(self, number: str, replaceable: bool) -> None:
        self.grid("local")
        self.status.write_text(json.dumps({**json.loads(self.status.read_text()), "pending_id": number, "replaceable": replaceable}))

    def test_a_key_that_is_not_recorded_yet_is_handed_over_again(self):
        self.put_item()
        number, key = self.put_item()
        for replaceable in (False, True):
            self.pending(number, replaceable)
            self.assertEqual(self.give(), "")
            self.assertEqual((self.got()[-1], self.id_file.read_text().strip(), len(self.items())), (key, number, 2))

    def test_no_other_key_is_made_while_the_secrets_may_depend_on_one(self):
        other, _ = self.put_item()
        self.id_file.write_text(other + "\n")
        self.pending("0123456789abcdef", replaceable=False)
        said = self.give()
        self.assertIn("stay locked", said)
        self.assertIn("No other key was made", said)
        self.assertIn("keychain is locked", self.give(STUB_LOCKED="1"))
        self.assertEqual((self.got(), len(self.items()), self.id_file.read_text().strip()), ([], 1, other))
        self.pending("0123456789abcdef", replaceable=True)            # the grid has its own, which opens everything
        self.give()
        self.assertEqual(len(self.got()), 1)

    def test_a_locked_keychain_is_not_an_empty_one(self):
        number, _ = self.put_item()
        self.grid("host", number)
        said = self.give(STUB_LOCKED="1")
        self.assertIn("keychain is locked", said)
        self.assertIn("Nothing is lost", said)
        self.grid("local")
        self.id_file.write_text(number + "\n")
        self.assertIn("stays in the grid", self.give(STUB_LOCKED="1"))
        self.assertEqual((self.got(), len(self.items())), ([], 1))
        self.assertNotIn("security -i", self.log.read_text())

    def test_a_key_that_was_not_stored_is_not_used(self):
        self.assertIn("stays in the grid", self.give(STUB_FULL="1"))
        self.assertEqual((self.got(), self.items(), self.id_file.exists()), ([], {}, False))

    def test_an_item_with_something_else_in_it_is_not_used(self):
        number, _ = self.put_item()
        next(self.chain.iterdir()).write_text(secrets.token_hex(32))
        self.grid("host", number)
        self.give()
        self.assertEqual(self.got(), [])

    def test_a_damaged_record_and_odd_answers(self):
        self.grid("unknown")
        self.assertIn("damaged", self.give())
        for text in ("", "not json", "{}", '{"store":"host","key_id":"$(touch x)"}'):
            self.status.write_text(text)
            self.give()
        self.grid("none", env={"store": "none", "host": "run", "key_id": "etc"})    # programs can be called that
        self.give()
        self.assertEqual(len(self.got()), 1)

    def test_a_grid_that_refuses_it_does_not_stop_the_start(self):
        self.assertIn("did not take the key", self.give(STUB_REFUSE="1"))

    def test_started_twice_at_the_same_moment(self):
        """The other one was faster: its key is used from now on, and the one made here is removed again."""
        number, key = self.put_item()
        status = json.loads(self.status.read_text())
        self.status.write_text(json.dumps({**status, "host_id": number}))
        self.assertEqual(self.give(STUB_REFUSE="1"), "")
        self.assertEqual((self.items(), self.id_file.read_text().strip()), ({number: key}, number))
        self.give()
        self.assertEqual(self.got(), [key])

    def test_a_refused_key_stays_when_no_other_one_is_here(self):
        for host_id in (None, "0123456789abcdef", "$(touch x)"):
            self.status.write_text(json.dumps({**json.loads(self.status.read_text()), "host_id": host_id}))
            self.assertIn("did not take the key", self.give(STUB_REFUSE="1"))
            self.assertEqual(list(self.items()), [self.id_file.read_text().strip()])

    def test_every_way_to_start_hands_it_over_after_the_ui_is_up(self):
        quiet = "wait_ui() { echo up >> \"$STUB_LOG\"; }; ui_up() { echo up >> \"$STUB_LOG\"; }; vm_boot() { :; }; open_ui() { :; }; " \
                "copy_code() { :; }; provision() { :; }; find_repo() { REPO=/x; }; install_cli() { :; }; install_app() { :; }; " \
                "version_args() { VERSION_ARGS=(); }; repo_version() { echo 1.0.0; }; resolve_lima_installed() { :; }; " \
                "vm_sizes() { echo 4 8 50; }; check_sizes() { :; }; "
        for command in ("cmd_start", "cmd_open", "cmd_upgrade", "cmd_resources --memory 9 --yes"):
            with self.subTest(command):
                self.log.write_text("")
                self.delivered.unlink(missing_ok=True)
                done = self.run_script(quiet + command)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(len(self.got()), 1)
                lines = self.log.read_text().splitlines()
                self.assertLess(lines.index("up"), next(n for n, line in enumerate(lines) if line.endswith("secrets-key")))
        # A release that the grid refuses: the VM was started for it and goes on with what it had.
        self.delivered.unlink(missing_ok=True)
        refused = "guest() { case \"$*\" in *provision.sh*) return 1 ;; *) \"$LIMACTL\" shell \"$@\" ;; esac; }; LIMACTL=limactl; "
        done = self.run_script(quiet.replace("provision() { :; }; ", "") + refused + "cmd_upgrade")
        self.assertEqual(done.returncode, 5, done.stderr)
        self.assertEqual(len(self.got()), 1)
        body = function_body(cli_text(), "cmd_install")
        self.assertLess(body.index('wait_ui "$new_port"'), body.index("give_key"))

    def test_uninstalling(self):
        other, _ = self.put_item()
        self.give()
        mine = self.id_file.read_text().strip()
        done = self.run_script("find_usable_lima() { LIMACTL=$STUB_LOG; return 0; }; lima_() { :; }; lima_logged() { :; }; "
                               "agent_loaded() { return 1; }; vm_state() { echo Stopped; }; cmd_uninstall --keep-vm --yes")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual((set(self.items()), self.id_file.read_text().strip()), ({other, mine}, mine))      # the VM needs it
        done = self.run_script("find_usable_lima() { LIMACTL=$STUB_LOG; return 0; }; lima_() { :; }; lima_logged() { :; }; "
                               "agent_loaded() { return 1; }; vm_state() { echo Stopped; }; cmd_uninstall --yes")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(set(self.items()), {other})            # never an item that this installation did not record
        self.assertFalse(self.ct_home.exists())


class TextTests(unittest.TestCase):
    def test_the_tool_is_called_by_its_full_path_and_in_few_places(self):
        text = cli_text()
        self.assertIn('SECURITY="${CYBERTRON_SECURITY:-/usr/bin/security}"', text)
        self.assertEqual(len(re.findall(r'"\$SECURITY" ', text)), 4)
        self.assertNotRegex(text, r"(?m)^\s*security ")

    def test_every_launcher_test_stays_away_from_the_real_keychain(self):
        for path in Path(__file__).parent.glob("test_mac_*.py"):
            if path.name == "test_mac_live.py":         # a real installation, only when it is asked for
                continue
            text = path.read_text()
            homes = len(re.findall(r'(?<!\{)"CYBERTRON_HOME": ', text))      # after a brace: what a plist should say
            self.assertEqual(homes, text.count('"CYBERTRON_SECURITY": '), path.name)


if __name__ == "__main__":
    unittest.main()
