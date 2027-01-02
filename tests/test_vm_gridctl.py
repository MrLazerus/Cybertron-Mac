"""gridctl (vm/gridctl) in DRY_RUN mode: argument validation, JSON contract, idempotency,
config files and the generated nft ruleset. Runs on macOS/Linux without root.

DRY_RUN=1 makes gridctl print the commands it would run (JSON "commands") instead of running
them; GRIDCTL_ROOT relocates /etc/cybertron, /run/cybertron and /etc/sudoers.d into a temp dir.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
GRIDCTL = REPO / "vm" / "gridctl"


def load_module(root=None):
    """Import gridctl as a module. With `root` it is imported in dry-run mode with all system
    paths relocated below that directory (DRY/ROOT are read at import time)."""
    loader = importlib.machinery.SourceFileLoader("gridctl_under_test", str(GRIDCTL))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    env = {"DRY_RUN": "1", "GRIDCTL_ROOT": str(root)} if root is not None else {}
    with mock.patch.dict(os.environ, env):
        loader.exec_module(module)
    return module


class GridctlCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "etc/cybertron/programs").mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def run_ctl(self, *args, stdin=None, env_extra=None, dry=True):
        env = {k: v for k, v in os.environ.items() if k not in ("DRY_RUN", "GRIDCTL_ROOT")}
        if dry:
            env["DRY_RUN"] = "1"
            env["GRIDCTL_ROOT"] = str(self.root)
        env.update(env_extra or {})
        proc = subprocess.run(
            [sys.executable, str(GRIDCTL), *args],
            input=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, env=env, timeout=60,
        )
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, "exactly one JSON object on stdout, got: %r" % proc.stdout)
        return proc.returncode, json.loads(lines[0]), proc.stderr

    def ok(self, *args, **kwargs):
        code, data, err = self.run_ctl(*args, **kwargs)
        self.assertEqual(code, 0, "gridctl %s failed: %s %s" % (args, data, err))
        self.assertNotIn("error", data)
        return data

    def fails(self, *args, **kwargs):
        code, data, _ = self.run_ctl(*args, **kwargs)
        self.assertNotEqual(code, 0, "gridctl %s should have failed: %s" % (args, data))
        self.assertIn("error", data)
        self.assertEqual(data.get("commands"), None)
        return data["error"]

    def conf(self, slug):
        text = (self.root / "etc/cybertron/programs" / (slug + ".conf")).read_text()
        return dict(line.split("=", 1) for line in text.splitlines())


class TestValidation(GridctlCase):
    def test_bad_slugs_are_rejected_everywhere(self):
        bad = ["", "Scout", "9lives", "-x", "a_b", "a b", "a;id", "../etc", "a" * 25, "scout\n", "$(id)", "a/b"]
        for slug in bad:
            for cmd in (["program-create", slug, "10"], ["program-delete", slug], ["desktop-start", slug],
                        ["desktop-stop", slug], ["desktop-restart", slug], ["program-status", slug],
                        ["program-env", slug], ["program-sudo", slug, "on"], ["program-internet", slug, "off"],
                        ["session-prep", slug]):
                code, data, _ = self.run_ctl(*cmd, stdin="")
                self.assertEqual(code, 2, "%r accepted by %s" % (slug, cmd[0]))
                self.assertIn("error", data)
        self.assertEqual(list((self.root / "etc/cybertron/programs").iterdir()), [])

    def test_longest_valid_slug(self):
        slug = "a" + "b" * 23
        self.assertEqual(self.ok("program-create", slug, "10")["user"], "program-" + slug)

    def test_bad_display_numbers(self):
        for value in ["", "x", "-1", "9", "256", "10.5", "1e2", "10 ", "0x10", "99999", "+10"]:
            code, data, _ = self.run_ctl("program-create", "scout", value)
            self.assertEqual(code, 2, "display %r accepted" % value)

    def test_on_off_is_strict(self):
        self.ok("program-create", "scout", "10")
        for value in ["ON", "true", "1", "", "on;id", "off "]:
            self.assertEqual(self.run_ctl("program-sudo", "scout", value)[0], 2)
            self.assertEqual(self.run_ctl("program-internet", "scout", value)[0], 2)

    def test_unknown_command_and_arity(self):
        self.assertEqual(self.run_ctl("frobnicate")[0], 2)
        self.assertEqual(self.run_ctl()[0], 2)
        self.assertEqual(self.run_ctl("program-create", "scout")[0], 2)
        self.assertEqual(self.run_ctl("program-create", "scout", "10", "extra")[0], 2)
        self.assertEqual(self.run_ctl("list", "extra")[0], 2)
        self.assertEqual(self.run_ctl("firewall-sync", "x")[0], 2)

    def test_unknown_program(self):
        for cmd in (["desktop-start", "ghost"], ["program-status", "ghost"], ["program-sudo", "ghost", "on"],
                    ["program-internet", "ghost", "off"], ["program-env", "ghost"], ["session-prep", "ghost"]):
            code, data, _ = self.run_ctl(*cmd, stdin="")
            self.assertEqual(code, 1)
            self.assertIn("unknown program", data["error"])

    def test_requires_root_without_dry_run(self):
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("running as root")
        code, data, _ = self.run_ctl("list", dry=False)
        self.assertEqual(code, 1)
        self.assertIn("root", data["error"])

    def test_gridctl_root_is_ignored_without_dry_run(self):
        module_env = {"GRIDCTL_ROOT": str(self.root)}
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("running as root")
        code, data, _ = self.run_ctl("list", dry=False, env_extra=module_env)
        self.assertEqual(code, 1)  # still demands root: the override did not switch dry mode on


class TestProgramLifecycle(GridctlCase):
    def test_create_writes_conf_env_rundir_and_starts_units(self):
        data = self.ok("program-create", "scout", "12")
        self.assertEqual(data["display"], 12)
        self.assertEqual(data["cdp_port"], 9312)
        self.assertEqual(data["user"], "program-scout")
        self.assertTrue(data["created"])
        self.assertTrue(data["dry_run"])
        self.assertEqual(self.conf("scout"),
                         {"DISPLAY_NUM": "12", "CDP_PORT": "9312", "GEOMETRY": "1440x900", "INTERNET": "on"})
        conf_path = self.root / "etc/cybertron/programs/scout.conf"
        env_path = self.root / "etc/cybertron/programs/scout.env"
        self.assertEqual(stat.S_IMODE(conf_path.stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(env_path.stat().st_mode), 0o640)
        self.assertEqual(env_path.read_text(), "")
        run_dir = self.root / "run/cybertron/scout"
        self.assertTrue(run_dir.is_dir())
        self.assertEqual(stat.S_IMODE(run_dir.stat().st_mode), 0o2770)

        joined = "\n".join(data["commands"])
        self.assertIn("useradd --create-home --home-dir /home/program-scout --shell /bin/bash --groups cybertron-programs", joined)
        self.assertIn("runuser -u program-scout --", joined)
        self.assertIn("/opt/cybertron/vm/session/program-defaults.sh", joined)
        self.assertIn("systemctl enable cybertron-desktop@scout.service cybertron-programd@scout.service", joined)
        self.assertIn("systemctl start cybertron-desktop@scout.service", joined)
        self.assertIn("systemctl start cybertron-programd@scout.service", joined)
        self.assertIn("nft -f -", joined)
        order = [c for c in data["commands"] if c.startswith("systemctl start")]
        self.assertEqual(order, ["systemctl start cybertron-desktop@scout.service",
                                 "systemctl start cybertron-programd@scout.service"])

    def test_create_is_idempotent_and_keeps_settings(self):
        self.ok("program-create", "scout", "10")
        self.ok("program-internet", "scout", "off")
        self.ok("program-env", "scout", stdin="API_KEY=abc\n")
        again = self.ok("program-create", "scout", "10")
        self.assertFalse(again["created"])
        self.assertNotIn("useradd", "\n".join(again["commands"]))
        self.assertEqual(self.conf("scout")["INTERNET"], "off")
        self.assertEqual((self.root / "etc/cybertron/programs/scout.env").read_text(), "API_KEY=abc\n")

    def test_display_conflicts(self):
        self.ok("program-create", "scout", "10")
        self.assertIn("already used", self.fails("program-create", "vault", "10"))
        self.assertIn("already exists on display 10", self.fails("program-create", "scout", "11"))
        self.assertFalse((self.root / "etc/cybertron/programs/vault.conf").exists())

    def test_delete_removes_everything_and_is_idempotent(self):
        self.ok("program-create", "scout", "10")
        self.ok("program-sudo", "scout", "on")
        data = self.ok("program-delete", "scout")
        joined = "\n".join(data["commands"])
        self.assertIn("systemctl disable cybertron-programd@scout.service cybertron-desktop@scout.service", joined)
        self.assertIn("userdel --remove program-scout", joined)
        self.assertIn("pkill -KILL -U program-scout", joined)
        for rel in ("etc/cybertron/programs/scout.conf", "etc/cybertron/programs/scout.env",
                    "etc/sudoers.d/cybertron-program-scout", "run/cybertron/scout", "var/lib/cybertron-tmp/scout"):
            self.assertFalse((self.root / rel).exists(), rel)
        self.assertNotIn("program-scout", (self.root / "etc/cron.deny").read_text())
        self.ok("program-delete", "scout")
        self.assertEqual(self.ok("list")["programs"], [])

    def test_desktop_commands(self):
        self.ok("program-create", "scout", "10")
        start = self.ok("desktop-start", "scout")["commands"]
        self.assertLess(start.index("systemctl start cybertron-desktop@scout.service"),
                        start.index("systemctl start cybertron-programd@scout.service"))
        for name in ("code-offline-ab12", "other"):
            (self.root / "run/cybertron/scout" / name).write_text("")
        stop = self.ok("desktop-stop", "scout")["commands"]
        # Nothing of the program is left, so nothing of its commands without network is either.
        self.assertFalse((self.root / "run/cybertron/scout/code-offline-ab12").exists())
        self.assertTrue((self.root / "run/cybertron/scout/other").exists())
        self.assertLess(stop.index("systemctl stop cybertron-programd@scout.service"),
                        stop.index("systemctl stop cybertron-desktop@scout.service"))
        # stop is uid-wide: whatever the program started outside the two units dies too, but only
        # after both units are down (a kill before that would just trigger Restart=on-failure)
        for sweep in ("loginctl terminate-user program-scout", "loginctl disable-linger program-scout",
                      "pkill -KILL -U program-scout"):
            self.assertLess(stop.index("systemctl stop cybertron-desktop@scout.service"), stop.index(sweep))
        restart = self.ok("desktop-restart", "scout")["commands"]
        self.assertLess(restart.index("systemctl stop cybertron-desktop@scout.service"),
                        restart.index("systemctl start cybertron-desktop@scout.service"))
        self.assertLess(restart.index("systemctl start cybertron-desktop@scout.service"),
                        restart.index("systemctl start cybertron-programd@scout.service"))
        self.assertLess(restart.index("pkill -KILL -U program-scout"),
                        restart.index("systemctl start cybertron-desktop@scout.service"))

    def test_status_and_list_shapes(self):
        self.ok("program-create", "scout", "10")
        self.ok("program-create", "vault", "11")
        status = self.ok("program-status", "scout")
        self.assertEqual(status["display"], 10)
        for key in ("desktop", "programd"):
            self.assertIn(status[key], ("active", "inactive", "failed", "activating"))
        self.assertIn(status["firewall"], ("ok", "missing"))
        listing = self.ok("list")["programs"]
        self.assertEqual([b["slug"] for b in listing], ["scout", "vault"])
        self.assertEqual([b["display"] for b in listing], [10, 11])
        for program in listing:
            self.assertEqual(set(program) >= {"slug", "display", "desktop", "programd"}, True)

    def test_list_ignores_junk_conf_files(self):
        self.ok("program-create", "scout", "10")
        programs = self.root / "etc/cybertron/programs"
        (programs / "Bad Name.conf").write_text("DISPLAY_NUM=11\n")
        (programs / "broken.conf").write_text("DISPLAY_NUM=11; rm -rf /\n")
        (programs / "range.conf").write_text("DISPLAY_NUM=4\n")
        self.assertEqual([b["slug"] for b in self.ok("list")["programs"]], ["scout"])

    def test_session_prep(self):
        self.ok("program-create", "scout", "10")
        run_dir = self.root / "run/cybertron/scout"
        (run_dir / "vnc.sock").write_text("stale")
        (run_dir / "session.env").write_text("stale")
        data = self.ok("session-prep", "scout")
        self.assertFalse((run_dir / "vnc.sock").exists())
        self.assertFalse((run_dir / "session.env").exists())
        self.assertEqual(stat.S_IMODE(run_dir.stat().st_mode), 0o2770)
        self.assertIn("check holders of abstract X socket @/tmp/.X11-unix/X10", data["commands"])

    def test_private_tmp_is_created_with_the_program(self):
        self.ok("program-create", "scout", "10")
        base = self.root / "var/lib/cybertron-tmp"
        self.assertEqual(stat.S_IMODE(base.stat().st_mode), 0o700)  # other programs cannot even traverse
        for path in (base / "scout", base / "scout/.X11-unix"):
            self.assertTrue(path.is_dir())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o1777)

    def test_session_prep_clears_any_squat_on_the_x_paths(self):
        """A directory, a symlink or a foreign file at the lock/socket path must all go
        (the old code skipped directories, so `mkdir /tmp/.X10-lock` blocked the desktop)."""
        self.ok("program-create", "scout", "10")
        tmp = self.root / "var/lib/cybertron-tmp/scout"
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "keep").write_text("keep")
        (tmp / ".X10-lock").mkdir()
        (tmp / ".X10-lock/x").write_text("x")
        os.symlink(str(outside), str(tmp / ".X11-unix/X10"))
        (tmp / ".X11-lock").write_text("     99999\n")  # another display: not ours to touch
        (tmp / "work.txt").write_text("program data")
        self.ok("session-prep", "scout")
        self.assertFalse(os.path.lexists(str(tmp / ".X10-lock")))
        self.assertFalse(os.path.lexists(str(tmp / ".X11-unix/X10")))
        self.assertEqual((outside / "keep").read_text(), "keep")  # the symlink was removed, not followed
        self.assertTrue((tmp / ".X11-lock").exists())
        self.assertEqual((tmp / "work.txt").read_text(), "program data")
        self.assertEqual(stat.S_IMODE((tmp / ".X11-unix").stat().st_mode), 0o1777)

    def test_private_tmp_cannot_be_redirected_by_a_planted_symlink(self):
        self.ok("program-create", "scout", "10")
        tmp = self.root / "var/lib/cybertron-tmp/scout"
        victim = self.root / "victim"
        victim.mkdir(mode=0o700)
        os.rmdir(str(tmp / ".X11-unix"))
        os.symlink(str(victim), str(tmp / ".X11-unix"))
        self.ok("session-prep", "scout")
        self.assertFalse(os.path.islink(str(tmp / ".X11-unix")))
        self.assertTrue((tmp / ".X11-unix").is_dir())
        self.assertEqual(stat.S_IMODE(victim.stat().st_mode), 0o700)  # never chmod'ed through the link

    def test_programs_get_no_cron_and_no_user_manager(self):
        (self.root / "etc").mkdir(exist_ok=True)
        (self.root / "etc/cron.deny").write_text("mallory\nprogram-gone\n")
        data = self.ok("program-create", "scout", "10")
        self.ok("program-create", "vault", "11")
        self.assertEqual((self.root / "etc/cron.deny").read_text().split(), ["mallory", "program-scout", "program-vault"])
        self.assertFalse((self.root / "etc/at.deny").exists())  # at is not installed
        self.assertIn("mask user@20010.service", data["commands"])
        self.ok("firewall-sync")  # idempotent
        self.assertEqual((self.root / "etc/cron.deny").read_text().split(), ["mallory", "program-scout", "program-vault"])

    def test_cron_allow_list_is_left_alone(self):
        (self.root / "etc").mkdir(exist_ok=True)
        (self.root / "etc/cron.allow").write_text("root\n")
        self.ok("program-create", "scout", "10")
        self.assertFalse((self.root / "etc/cron.deny").exists())
        self.assertEqual((self.root / "etc/cron.allow").read_text(), "root\n")


class TestEnvSudoInternet(GridctlCase):
    def setUp(self):
        super().setUp()
        self.ok("program-create", "scout", "10")
        self.env_file = self.root / "etc/cybertron/programs/scout.env"

    def test_env_replaces_file_without_restarting_programd(self):
        data = self.ok("program-env", "scout", stdin="NAS_USER=build\nNAS_PASS=p@ss w0rd=\"x\"\n\n_X1=\n")
        self.assertEqual(self.env_file.read_text(), "NAS_USER=build\nNAS_PASS=p@ss w0rd=\"x\"\n_X1=\n")
        self.assertEqual(stat.S_IMODE(self.env_file.stat().st_mode), 0o640)
        self.assertEqual(data["vars"], 3)
        # programd re-reads the file per command; a restart would cut off a running tool call
        self.assertFalse([c for c in data["commands"] if "cybertron-programd@scout" in c and "restart" in c])
        self.ok("program-env", "scout", stdin="")
        self.assertEqual(self.env_file.read_text(), "")

    def test_env_rejects_bad_lines_and_keeps_old_file(self):
        self.ok("program-env", "scout", stdin="KEEP=1\n")
        bad_inputs = [
            "lower=1\n", "1ABC=x\n", "NOEQUALS\n", "A B=1\n", "export FOO=1\n", "# comment\n",
            "GOOD=1\nbad line\n", "A=1\x00\n", "A=1\x1b[0m\n", "DUP=1\nDUP=2\n",
            "DISPLAY=:0\n", "LD_PRELOAD=/tmp/x.so\n", "PATH=/tmp\n", "CDP_PORT=1\n", "CYBERTRON_SLUG=x\n",
            " A=1\n",
        ]
        for text in bad_inputs:
            code, data, _ = self.run_ctl("program-env", "scout", stdin=text)
            self.assertEqual(code, 1, "accepted: %r" % text)
            self.assertIn("error", data)
            self.assertEqual(self.env_file.read_text(), "KEEP=1\n")

    def test_env_size_limit(self):
        code, data, _ = self.run_ctl("program-env", "scout", stdin="A=" + "x" * (300 * 1024) + "\n")
        self.assertEqual(code, 1)
        self.assertIn("too large", data["error"])

    def test_sudo_on_off(self):
        path = self.root / "etc/sudoers.d/cybertron-program-scout"
        data = self.ok("program-sudo", "scout", "on")
        self.assertEqual(data["sudo"], "on")
        text = path.read_text()
        self.assertIn("program-scout ALL=(ALL:ALL) NOPASSWD: ALL\n", text)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o440)
        self.assertIn("visudo -cf <candidate>", data["commands"])
        self.assertNotIn(".", path.name)  # sudo skips sudoers.d files containing a dot
        self.assertEqual(self.ok("program-status", "scout")["sudo"], "on")
        self.ok("program-sudo", "scout", "on")
        self.assertEqual(self.ok("program-sudo", "scout", "off")["sudo"], "off")
        self.assertFalse(path.exists())
        self.ok("program-sudo", "scout", "off")
        leftovers = [p.name for p in (self.root / "etc/sudoers.d").iterdir()]
        self.assertEqual(leftovers, [])

    def test_internet_recorded_and_firewall_synced(self):
        data = self.ok("program-internet", "scout", "off")
        self.assertEqual(self.conf("scout")["INTERNET"], "off")
        self.assertIn("nft -f -", data["commands"])
        # the resolver API (D-Bus and varlink socket) is closed for the program as well
        policy = self.root / "etc/dbus-1/system.d/cybertron-offline.conf"
        root = ET.fromstring(policy.read_text().split("busconfig.dtd\">", 1)[1])
        self.assertEqual([p.get("user") for p in root.findall("policy")], ["program-scout"])
        denied = [d.get("send_destination") for d in root.find("policy").findall("deny")]
        self.assertIn("org.freedesktop.resolve1", denied)
        self.assertTrue(any("ReloadConfig" in c for c in data["commands"]))
        self.assertTrue(any(c.startswith("acl /run/systemd/resolve/io.systemd.Resolve") and c.endswith("[20010]")
                            for c in data["commands"]), data["commands"])
        back = self.ok("program-internet", "scout", "on")
        self.assertEqual(ET.fromstring(policy.read_text().split("busconfig.dtd\">", 1)[1]).findall("policy"), [])
        self.assertTrue(any(c.endswith("deny uids []") for c in back["commands"]))
        self.ok("program-internet", "scout", "on")
        self.assertEqual(self.conf("scout")["INTERNET"], "on")
        self.assertEqual(self.conf("scout")["DISPLAY_NUM"], "10")


class TestFirewall(GridctlCase):
    def test_empty_ruleset(self):
        data = self.ok("firewall-sync")
        rules = data["ruleset"]
        self.assertEqual(data["programs"], 0)
        self.assertIn("table inet cybertron\ndelete table inet cybertron\ntable inet cybertron {", rules)
        self.assertNotIn("skuid", rules)
        self.assertEqual(rules.count("{"), rules.count("}"))

    def test_rules_for_two_programs(self):
        self.ok("program-create", "scout", "10")
        self.ok("program-create", "vault", "11")
        self.ok("program-internet", "vault", "off")
        data = self.ok("firewall-sync")
        rules = data["ruleset"]
        self.assertEqual(data["programs"], 2)
        # dry-run uids are 20000 + display
        self.assertIn("meta skuid { 20010, 20011 } fib daddr type local tcp dport 7717 reject with tcp reset", rules)
        # Ollama on the Windows host (no login) is closed to every program, INTERNET=on included
        self.assertIn('meta skuid { 20010, 20011 } tcp dport 11434 reject with tcp reset comment "local-llm"', rules)
        self.assertIn("fib daddr type local tcp dport 9310 meta skuid != 20010 reject with tcp reset", rules)
        self.assertIn("fib daddr type local tcp dport 9311 meta skuid != 20011 reject with tcp reset", rules)
        self.assertIn('meta skuid { 20011 } oifname != "lo" reject', rules)
        self.assertIn("meta skuid { 20011 } udp dport { 53, 5353, 5355 } reject", rules)
        self.assertIn("meta skuid { 20011 } tcp dport { 53, 853, 5355 } reject with tcp reset", rules)
        self.assertNotIn('meta skuid { 20010 } oifname', rules)
        self.assertNotIn('meta skuid { 20010, 20011 } oifname', rules)
        self.assertIn("hook output", rules)
        self.assertIn("hook input", rules)
        self.assertEqual(rules.count("{"), rules.count("}"))
        # the DNS block must come before the generic non-loopback reject, and both after CDP rules
        self.assertLess(rules.index("udp dport { 53"), rules.index('oifname != "lo" reject'))

    def test_server_port_from_env_file(self):
        (self.root / "etc/cybertron/cybertron.env").write_text("CYBERTRON_BIND=0.0.0.0\nCYBERTRON_PORT=8123\n")
        self.ok("program-create", "scout", "10")
        rules = self.ok("firewall-sync")["ruleset"]
        self.assertIn("tcp dport 8123 reject", rules)
        self.assertNotIn("7717", rules)

    def test_bad_port_in_env_file_falls_back(self):
        (self.root / "etc/cybertron/cybertron.env").write_text("CYBERTRON_PORT=80; flush ruleset\n")
        self.ok("program-create", "scout", "10")
        rules = self.ok("firewall-sync")["ruleset"]
        self.assertIn("tcp dport 7717 reject", rules)
        self.assertNotIn("flush", rules)

    def test_build_ruleset_is_pure_and_matches_example(self):
        module = load_module()
        rules = module.build_ruleset(
            [
                {"slug": "vault", "uid": 1002, "display": 11, "cdp_port": 9311, "internet": "off"},
                {"slug": "scout", "uid": 1001, "display": 10, "cdp_port": 9310, "internet": "on",
                 "localnet": [module.parse_localnet_entry("192.168.1.20:631"),
                              module.parse_localnet_entry("10.8.0.0/16")]},
            ],
            7717,
            module.ui_policy({"CYBERTRON_BIND": "0.0.0.0", "CYBERTRON_ALLOW_FROM": "192.168.64.1"}, 7717),
            ["10.255.255.254"],
        )
        example = (REPO / "vm/nft/cybertron.example.nft").read_text()

        def body(text):
            lines = []
            for line in text.splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    lines.append(line)
            return lines

        self.assertEqual(body(rules), body(example))


LISTING_ONE_OFF = """table inet cybertron {
	chain output {
		type filter hook output priority filter; policy accept;
		meta skuid 1002 fib daddr type local tcp dport 7717 reject with tcp reset
		meta skuid 1002 tcp dport 7717 reject with tcp reset comment "ui-port any"
		meta skuid 1002 tcp dport 7718 reject with tcp reset comment "link-port any"
		meta skuid 1002 tcp dport 11434 reject with tcp reset comment "local-llm"
		meta skuid 1002 fib daddr type local tcp dport 5910-6255 reject with tcp reset
		fib daddr type local tcp dport 9311 meta skuid != 1002 reject with tcp reset comment "cdp solo"
		meta skuid 1002 udp dport { 53, 5353, 5355 } reject
		meta skuid 1002 tcp dport { 53, 853, 5355 } reject with tcp reset
		meta skuid 1002 oifname != "lo" meta l4proto tcp reject with tcp reset
		meta skuid 1002 oifname != "lo" reject
		meta skuid 1002 jump program_lan
	}

	chain program_lan {
		fib daddr type local return
		ip daddr { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/3 } meta l4proto tcp reject with tcp reset
		ip daddr { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/3 } reject with icmp port-unreachable
		ip6 daddr { 64:ff9b::/104, 64:ff9b::a00:0/104, 64:ff9b::6440:0/106, 64:ff9b::7f00:0/104, 64:ff9b::a9fe:0/112, 64:ff9b::ac10:0/108, 64:ff9b::c0a8:0/112, 64:ff9b::e000:0/99, 64:ff9b:1::/48, fc00::/7, fe80::/10, ff00::/8 } meta l4proto tcp reject with tcp reset
		ip6 daddr { 64:ff9b::/104, 64:ff9b::a00:0/104, 64:ff9b::6440:0/106, 64:ff9b::7f00:0/104, 64:ff9b::a9fe:0/112, 64:ff9b::ac10:0/108, 64:ff9b::c0a8:0/112, 64:ff9b::e000:0/99, 64:ff9b:1::/48, fc00::/7, fe80::/10, ff00::/8 } reject with icmpv6 port-unreachable comment "lan 141e942c1f39"
	}

	chain input {
		type filter hook input priority filter; policy accept;
		iifname != "lo" tcp dport 5910-6255 drop
	}
}
"""
LISTING_TWO = """table inet cybertron {
	chain output {
		type filter hook output priority filter; policy accept;
		meta skuid { 1001, 1002 } fib daddr type local tcp dport 7717 reject with tcp reset
		meta skuid { 1001, 1002 } tcp dport 7717 reject with tcp reset comment "ui-port any"
		meta skuid { 1001, 1002 } tcp dport 7718 reject with tcp reset comment "link-port any"
		meta skuid { 1001, 1002 } tcp dport 11434 reject with tcp reset comment "local-llm"
		meta skuid { 1001, 1002 } fib daddr type local tcp dport 5910-6255 reject with tcp reset
		fib daddr type local tcp dport 9310 meta skuid != 1001 reject with tcp reset comment "cdp b"
		fib daddr type local tcp dport 9311 meta skuid != 1002 reject with tcp reset comment "cdp solo"
		meta skuid { 1001, 1002 } jump program_lan
	}

	chain program_lan {
		fib daddr type local return
		ip daddr { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/3 } meta l4proto tcp reject with tcp reset
		ip daddr { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/3 } reject with icmp port-unreachable
		ip6 daddr { 64:ff9b::/104, 64:ff9b::a00:0/104, 64:ff9b::6440:0/106, 64:ff9b::7f00:0/104, 64:ff9b::a9fe:0/112, 64:ff9b::ac10:0/108, 64:ff9b::c0a8:0/112, 64:ff9b::e000:0/99, 64:ff9b:1::/48, fc00::/7, fe80::/10, ff00::/8 } meta l4proto tcp reject with tcp reset
		ip6 daddr { 64:ff9b::/104, 64:ff9b::a00:0/104, 64:ff9b::6440:0/106, 64:ff9b::7f00:0/104, 64:ff9b::a9fe:0/112, 64:ff9b::ac10:0/108, 64:ff9b::c0a8:0/112, 64:ff9b::e000:0/99, 64:ff9b:1::/48, fc00::/7, fe80::/10, ff00::/8 } reject with icmpv6 port-unreachable comment "lan 141e942c1f39"
	}

	chain input {
		type filter hook input priority filter; policy accept;
		iifname != "lo" tcp dport 5910-6255 drop
	}
}
"""


def program(slug, uid, display, internet="on"):
    return {"slug": slug, "uid": uid, "display": display, "cdp_port": 9300 + display, "internet": internet}


class TestLiveFirewallCheck(unittest.TestCase):
    """live_rules_missing() against real `nft list table inet cybertron` output (nft 1.0.9;
    the program_lan chain as nft 1.0.9 on Ubuntu 24.04 prints it: 224/4 and 240/4 merged)."""

    @classmethod
    def setUpClass(cls):
        cls.module = load_module()

    def missing(self, listing, programs, port=7717):
        return self.module.live_rules_missing(listing, programs, port)

    def test_matching_tables(self):
        self.assertEqual(self.missing(LISTING_ONE_OFF, [program("solo", 1002, 11, "off")]), [])
        self.assertEqual(self.missing(LISTING_TWO, [program("b", 1001, 10), program("solo", 1002, 11)]), [])
        self.assertEqual(self.missing(LISTING_TWO, []), [])

    def test_flushed_or_foreign_table(self):
        programs = [program("b", 1001, 10), program("solo", 1002, 11)]
        self.assertEqual(self.missing("", programs), ["b", "solo"])
        self.assertEqual(self.missing("table inet cybertron {\n}\n", programs), ["b", "solo"])
        self.assertEqual(self.missing("", []), ["*"])  # the input chain is gone too

    def test_program_without_rules_is_reported(self):
        programs = [program("b", 1001, 10), program("solo", 1002, 11), program("new", 1003, 12)]
        self.assertEqual(self.missing(LISTING_TWO, programs), ["new"])

    def test_table_without_the_any_address_ui_port_rule_is_reloaded(self):
        """A table loaded by an earlier version only kept programs from the port on local addresses.
        Without a login the port must also be closed to them through a host-side port forward."""
        old = "\n".join(line for line in LISTING_TWO.splitlines() if "ui-port any" not in line)
        self.assertEqual(self.missing(old, [program("b", 1001, 10), program("solo", 1002, 11)]), ["b", "solo"])
        only_any = "\n".join(line for line in LISTING_TWO.splitlines()
                             if "fib daddr type local tcp dport 7717" not in line)
        self.assertEqual(self.missing(only_any, [program("b", 1001, 10)]), ["b"])

    def test_rules_without_the_port_for_devices_are_outdated(self):
        programs = [program("b", 1001, 10), program("solo", 1002, 11)]
        old = "\n".join(line for line in LISTING_TWO.splitlines() if "link-port any" not in line)
        self.assertEqual(self.missing(old, programs), ["b", "solo"])

    def test_the_port_for_devices(self):
        for port, link in ((7717, 7718), (7718, 7719), (8080, 7718)):
            rules = self.module.build_ruleset([program("b", 1001, 10)], port)
            self.assertIn('meta skuid { 1001 } tcp dport %d reject with tcp reset comment "link-port any"' % link, rules)
            self.assertEqual(self.module.link_port(port), link)

    def test_table_without_the_local_llm_rule_is_reloaded(self):
        """Ollama on the Windows host has no login: a table from before that rule lets programs reach it."""
        old = "\n".join(line for line in LISTING_TWO.splitlines() if "local-llm" not in line)
        self.assertEqual(self.missing(old, [program("b", 1001, 10), program("solo", 1002, 11)]), ["b", "solo"])

    def test_table_without_the_lan_chain_is_reloaded(self):
        """A table from before the home-network block lets programs reach the LAN."""
        programs = [program("b", 1001, 10), program("solo", 1002, 11)]
        old = "\n".join(line for line in LISTING_TWO.splitlines() if "jump program_lan" not in line)
        self.assertEqual(self.missing(old, programs), ["b", "solo"])
        old = LISTING_TWO.replace("lan 141e942c1f39", "lan 000000000000")
        self.assertEqual(self.missing(old, programs), ["b", "solo"])

    def test_internet_off_needs_its_own_rules(self):
        self.assertEqual(self.missing(LISTING_TWO, [program("b", 1001, 10), program("solo", 1002, 11, "off")]), ["solo"])

    def test_numbers_are_not_confused(self):
        # a uid that equals the server port / a port in the table must not count as "present"
        self.assertEqual(self.missing(LISTING_TWO, [program("x", 7717, 12)]), ["x"])
        self.assertEqual(self.missing(LISTING_TWO, [program("x", 9310, 12)]), ["x"])
        # uid 100 is not "in" { 1001, 1002 }
        self.assertEqual(self.missing(LISTING_TWO, [program("b", 100, 10)]), ["b"])
        # other server port, other CDP port, renamed program
        self.assertEqual(self.missing(LISTING_TWO, [program("b", 1001, 10)], port=7718), ["b"])
        self.assertEqual(self.missing(LISTING_TWO, [program("b", 1001, 13)]), ["b"])
        self.assertEqual(self.missing(LISTING_TWO, [program("c", 1001, 10)]), ["c"])

    def test_generated_ruleset_passes_its_own_check(self):
        programs = [program("b", 1001, 10), program("solo", 1002, 11, "off")]
        self.assertEqual(self.missing(self.module.build_ruleset(programs, 7717), programs), [])


class DryModuleCase(unittest.TestCase):
    """gridctl imported in dry-run mode below a temp root, for tests that patch its helpers."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "etc/cybertron/programs").mkdir(parents=True)
        self.module = load_module(self.root)
        self.addCleanup(self._tmp.cleanup)

    def commands(self):
        return list(self.module.COMMANDS_LOG)


class TestFailClosed(DryModuleCase):
    def test_program_create_does_not_start_units_when_rules_cannot_be_applied(self):
        module = self.module

        def broken():
            raise module.GridError("nft -f - failed (exit 1): boom")

        with mock.patch.object(module, "firewall_apply", broken):
            with self.assertRaises(module.GridError):
                module.cmd_program_create("scout", 10)
        self.assertFalse(any(c.startswith("systemctl start") for c in self.commands()), self.commands())
        self.assertFalse(any(c.startswith("systemctl stop") for c in self.commands()))

    def test_desktop_start_and_restart_refuse_without_rules(self):
        module = self.module
        module.cmd_program_create("scout", 10)
        for action in ("start", "restart"):
            del module.COMMANDS_LOG[:]

            def broken():
                raise module.GridError("nft not found")

            with mock.patch.object(module, "firewall_state", lambda slug: "missing"), \
                    mock.patch.object(module, "firewall_apply", broken):
                with self.assertRaises(module.GridError):
                    module.cmd_desktop(action, "scout")
            self.assertFalse(any(c.startswith("systemctl start") for c in self.commands()), action)

    def test_desktop_start_reloads_missing_rules_first(self):
        module = self.module
        module.cmd_program_create("scout", 10)
        del module.COMMANDS_LOG[:]
        states = iter(["missing", "ok"])
        with mock.patch.object(module, "firewall_state", lambda slug: next(states)):
            module.cmd_desktop("start", "scout")
        log = self.commands()
        self.assertLess(log.index("nft -f -"), log.index("systemctl start cybertron-desktop@scout.service"))

    def test_program_delete_still_cleans_up_while_nft_is_broken(self):
        module = self.module
        module.cmd_program_create("scout", 10)

        def broken():
            raise module.GridError("nft not found")

        with mock.patch.object(module, "firewall_apply", broken):
            result = module.cmd_program_delete("scout")
        self.assertTrue(result["ok"])
        self.assertTrue(result["firewall"].startswith("error:"))
        self.assertFalse((self.root / "etc/cybertron/programs/scout.conf").exists())

    def test_internet_toggle_rolls_back_config_and_rules(self):
        module = self.module
        module.cmd_program_create("scout", 10)
        module.cmd_program_internet("scout", "off")
        real_sockets = module.offline_sockets_apply
        calls = []

        def flaky(uids):
            calls.append(list(uids))
            if len(calls) == 1:
                raise module.GridError("cannot restrict /run/systemd/resolve/io.systemd.Resolve")
            return real_sockets(uids)

        with mock.patch.object(module, "offline_sockets_apply", flaky):
            with self.assertRaisesRegex(module.GridError, "not changed"):
                module.cmd_program_internet("scout", "on")
        # the config says "off" again, and the rules were re-applied for exactly that state
        self.assertEqual(module.read_conf("scout")["INTERNET"], "off")
        self.assertEqual(calls, [[], [20010]])

    def test_session_gate(self):
        module = self.module
        module.cmd_program_create("scout", 10)

        class Lock:
            closed = False

            def close(self):
                self.closed = True

        applied = []
        with mock.patch.object(module, "DRY", False), \
                mock.patch.object(module, "wsl_host_exposure", lambda: []), \
                mock.patch.object(module, "firewall_apply", lambda: applied.append(1) or {}):
            # rules live: nothing to do
            with mock.patch.object(module, "firewall_state", lambda slug: "ok"):
                module.session_gate("scout")
            self.assertEqual(applied, [])
            # rules gone, another gridctl holds the lock: refuse, do not touch the rules
            with mock.patch.object(module, "firewall_state", lambda slug: "missing"), \
                    mock.patch.object(module, "try_lock", lambda: None):
                with self.assertRaisesRegex(module.GridError, "refusing to start"):
                    module.session_gate("scout")
            self.assertEqual(applied, [])
            # rules gone, lock free (boot, automatic restart): reload, then verify
            lock = Lock()
            states = iter(["missing", "ok"])
            with mock.patch.object(module, "firewall_state", lambda slug: next(states)), \
                    mock.patch.object(module, "try_lock", lambda: lock):
                module.session_gate("scout")
            self.assertEqual(applied, [1])
            self.assertTrue(lock.closed)
            # reload "worked" but the rules are still not there: refuse
            lock = Lock()
            with mock.patch.object(module, "firewall_state", lambda slug: "missing"), \
                    mock.patch.object(module, "try_lock", lambda: lock):
                with self.assertRaisesRegex(module.GridError, "refusing to start"):
                    module.session_gate("scout")
            self.assertTrue(lock.closed)

            # reload fails: refuse
            def broken():
                raise module.GridError("nft -f - failed")

            lock = Lock()
            with mock.patch.object(module, "firewall_state", lambda slug: "missing"), \
                    mock.patch.object(module, "try_lock", lambda: lock), \
                    mock.patch.object(module, "firewall_apply", broken):
                with self.assertRaisesRegex(module.GridError, "without firewall rules"):
                    module.session_gate("scout")
            self.assertTrue(lock.closed)

    def test_session_gate_refuses_while_wsl_host_access_is_live(self):
        module = self.module
        module.cmd_program_create("scout", 10)
        override = self.root / "allow-wsl-host-access"
        with mock.patch.object(module, "DRY", False), \
                mock.patch.object(module, "WSL_OVERRIDE_FILE", str(override)), \
                mock.patch.object(module, "firewall_state", lambda slug: "ok"), \
                mock.patch.object(module, "wsl_host_exposure",
                                  lambda: ["Windows interop is enabled (binfmt_misc WSLInterop)"]):
            with self.assertRaisesRegex(module.GridError, "Windows interop is enabled.*wsl --terminate"):
                module.session_gate("scout")
            override.write_text("")  # provision.sh --wsl-keep-windows-drives
            module.session_gate("scout")

    def test_wsl_lockdown_disables_enabled_interop_entries(self):
        # WSL 3 keeps binfmt_misc/WSLInterop enabled whatever /etc/wsl.conf says
        module = self.module
        binfmt = self.root / "binfmt"
        binfmt.mkdir()
        (binfmt / "WSLInterop").write_text("enabled\ninterpreter /init\nflags: PF\n")
        (binfmt / "WSLInterop-late").write_text("disabled\n")
        override = self.root / "allow-wsl-host-access"
        with mock.patch.object(module, "DRY", False), \
                mock.patch.object(module, "BINFMT_DIR", str(binfmt)), \
                mock.patch.object(module, "WSL_OVERRIDE_FILE", str(override)), \
                mock.patch.object(module, "is_wsl", lambda: True), \
                mock.patch.object(module, "journal", lambda *a, **k: None):
            self.assertEqual(module.wsl_lockdown(), ["WSLInterop"])
            self.assertEqual((binfmt / "WSLInterop").read_text(), "0")
            self.assertEqual((binfmt / "WSLInterop-late").read_text(), "disabled\n")
            self.assertEqual(module.wsl_lockdown(), [])
            # --wsl-keep-windows-drives: left alone
            (binfmt / "WSLInterop").write_text("enabled\n")
            override.write_text("")
            self.assertEqual(module.wsl_lockdown(), [])
            self.assertEqual((binfmt / "WSLInterop").read_text(), "enabled\n")
        with mock.patch.object(module, "DRY", False), \
                mock.patch.object(module, "BINFMT_DIR", str(binfmt)), \
                mock.patch.object(module, "is_wsl", lambda: False):
            self.assertEqual(module.wsl_lockdown(), [])

    def test_wsl_exposure_is_empty_off_wsl(self):
        # macOS / a normal Linux VM: no "microsoft" kernel, nothing to report
        self.assertEqual(self.module.wsl_host_exposure(), [])


class TestStopIsUidWide(DryModuleCase):
    def fake_entry(self, uid):
        return mock.Mock(pw_uid=uid, pw_name="program-scout", pw_gid=uid, pw_dir="/home/program-scout")

    def test_only_program_accounts_are_ever_killed(self):
        module = self.module
        calls = []

        def fake_run(cmd, check=True, input_text=None, timeout=120):
            calls.append(cmd)
            return (1 if cmd[0] == "pgrep" else 0), "", ""

        with mock.patch.object(module, "DRY", False), mock.patch.object(module, "run", fake_run):
            # account exists but is not in cybertron-programs: hands off
            with mock.patch.object(module, "user_entry", lambda name: self.fake_entry(1500)), \
                    mock.patch.object(module, "user_in_program_group", lambda name: False):
                self.assertTrue(module.kill_user_processes("scout"))
            self.assertEqual(calls, [])
            # uid 0 can never be the target
            with mock.patch.object(module, "user_entry", lambda name: self.fake_entry(0)), \
                    mock.patch.object(module, "user_in_program_group", lambda name: True):
                self.assertTrue(module.kill_user_processes("scout"))
            self.assertEqual(calls, [])
            self.assertFalse(module.kill_uid_processes(0))
            self.assertEqual(calls, [])
            # a real program: sessions ended, lingering off, every process of the uid killed
            with mock.patch.object(module, "user_entry", lambda name: self.fake_entry(1500)), \
                    mock.patch.object(module, "user_in_program_group", lambda name: True):
                self.assertTrue(module.kill_user_processes("scout"))
        self.assertIn(["loginctl", "terminate-user", "program-scout"], calls)
        self.assertIn(["loginctl", "disable-linger", "program-scout"], calls)
        self.assertIn(["pkill", "-KILL", "-U", "1500"], calls)

    def test_desktop_stop_reports_survivors(self):
        module = self.module
        module.cmd_program_create("scout", 10)
        mark = Path(module.run_dir("scout")) / "code-offline-ab12"
        mark.write_text("")
        with mock.patch.object(module, "kill_user_processes", lambda slug: False):
            with self.assertRaisesRegex(module.GridError, "still running"):
                module.cmd_desktop("stop", "scout")
        self.assertTrue(mark.exists())          # something may be left: programd still has to know


class TestDisplaySquatters(DryModuleCase):
    """The abstract X socket name (@/tmp/.X11-unix/X<N>) is the one X resource a private /tmp
    cannot protect: session-prep evicts whoever holds it."""

    def run_evict(self, holders_sequence, own_uid=1500, users=None, program_group=("program-evil", "program-scout")):
        module = self.module
        users = users or {}
        sequence = list(holders_sequence)
        killed_uids, killed_pids = [], []

        def holders(display):
            self.assertEqual(display, 10)
            return sequence.pop(0) if len(sequence) > 1 else sequence[0]

        def getpwuid(uid):
            if uid not in users:
                raise KeyError(uid)
            return mock.Mock(pw_name=users[uid])

        with mock.patch.object(module, "DRY", False), \
                mock.patch.object(module, "x_display_holders", holders), \
                mock.patch.object(module, "user_entry", lambda name: mock.Mock(pw_uid=own_uid)), \
                mock.patch.object(module, "user_in_program_group", lambda name: name in program_group), \
                mock.patch.object(module, "kill_uid_processes", lambda uid, rounds=8: killed_uids.append(uid) or True), \
                mock.patch.object(module.pwd, "getpwuid", getpwuid), \
                mock.patch.object(module.os, "kill", lambda pid, sig: killed_pids.append(pid)), \
                mock.patch.object(module, "journal", lambda message: None):
            result = module.evict_display_squatters("scout", 10)
        return result, killed_uids, killed_pids

    def test_free_display(self):
        self.assertEqual(self.run_evict([{}]), ([], [], []))

    def test_foreign_program_is_evicted_completely_and_named(self):
        result, uids, pids = self.run_evict([{4242: 1601, 4243: 1601}, {}], users={1601: "program-evil"})
        self.assertEqual(result, ["program-evil"])
        self.assertEqual(uids, [1601])  # every process of the squatting account, respawn loop included
        self.assertEqual(pids, [])

    def test_own_stale_x_server_is_just_killed(self):
        result, uids, pids = self.run_evict([{777: 1500}, {}], users={1500: "program-scout"})
        self.assertEqual((result, uids, pids), ([], [], [777]))

    def test_non_program_holder_is_reported_not_killed(self):
        for uid, users in ((0, {0: "root"}), (1000, {1000: "grid"}), (1700, {})):
            with self.assertRaisesRegex(self.module.GridError, "not a Cybertron program"):
                self.run_evict([{55: uid}], users=users)
        # "program-" prefix alone is not enough: the account must be in the program group
        with self.assertRaisesRegex(self.module.GridError, "not a Cybertron program"):
            self.run_evict([{55: 1601}], users={1601: "program-evil"}, program_group=())

    def test_squatter_that_keeps_coming_back_fails_the_start(self):
        clock = iter(range(0, 100000))
        with mock.patch.object(self.module.time, "sleep", lambda seconds: None), \
                mock.patch.object(self.module.time, "time", lambda: next(clock)):
            with self.assertRaisesRegex(self.module.GridError, "still held"):
                self.run_evict([{4242: 1601}], users={1601: "program-evil"})

    @unittest.skipUnless(sys.platform.startswith("linux") and hasattr(socket, "AF_NETLINK"), "Linux only")
    def test_a_real_abstract_listener_is_found(self):
        module = load_module()
        display = 240 + os.getpid() % 10  # unlikely to be in use
        name = module.x_socket_name(display)
        self.assertEqual(module.x_display_holders(display), {})
        # bound but NOT listening: connect() cannot see it, the X server still cannot bind
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as squat:
            squat.bind(name)
            try:
                self.assertEqual(module.unix_diag_inodes(name), {os.fstat(squat.fileno()).st_ino})
            except OSError:
                self.skipTest("sock_diag not available here")
            self.assertEqual(module.x_display_holders(display), {os.getpid(): os.getuid()})
            squat.listen(1)
            self.assertEqual(module.x_display_holders(display), {os.getpid(): os.getuid()})
            # a datagram socket of the same name is a different name space for the kernel
            self.assertEqual(module.unix_diag_inodes(module.x_socket_name(display + 1)), set())
        self.assertEqual(module.x_display_holders(display), {})


class TestOfflineClosures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_module()

    def test_dbus_policy(self):
        text = self.module.offline_dbus_policy(["program-vault", "program-a", "evil\"><allow/>", "root"])
        self.assertTrue(text.startswith("<?xml"))
        root = ET.fromstring(text.split("busconfig.dtd\">", 1)[1])
        self.assertEqual(root.tag, "busconfig")
        policies = root.findall("policy")
        self.assertEqual([p.get("user") for p in policies], ["program-a", "program-vault"])  # only program accounts
        for policy in policies:
            self.assertEqual([d.get("send_destination") for d in policy.findall("deny")],
                             list(self.module.OFFLINE_DBUS_NAMES))
            self.assertEqual(len(list(policy)), len(self.module.OFFLINE_DBUS_NAMES))  # deny rules only
        self.assertIn("org.freedesktop.resolve1", self.module.OFFLINE_DBUS_NAMES)
        self.assertEqual(ET.fromstring(self.module.offline_dbus_policy([]).split("busconfig.dtd\">", 1)[1])
                         .findall("policy"), [])

    def test_deny_acl_layout(self):
        blob = self.module.deny_acl(0o666, [1002, 1001, 1002])
        self.assertEqual(struct.unpack_from("<I", blob)[0], 2)  # POSIX_ACL_XATTR_VERSION
        entries = [struct.unpack_from("<HHI", blob, 4 + 8 * i) for i in range((len(blob) - 4) // 8)]
        undefined = 0xFFFFFFFF
        self.assertEqual(entries, [
            (0x01, 6, undefined),  # owner keeps rw
            (0x02, 0, 1001),       # user:1001:---
            (0x02, 0, 1002),       # user:1002:---   (sorted, de-duplicated: the kernel insists)
            (0x04, 6, undefined),  # group
            (0x10, 6, undefined),  # mask = group bits, so the mode does not change
            (0x20, 6, undefined),  # other stays rw: everybody else may still connect
        ])
        tight = [struct.unpack_from("<HHI", self.module.deny_acl(0o640, [5]), 4 + 8 * i) for i in range(5)]
        self.assertEqual([(tag, perm) for tag, perm, _ in tight], [(1, 6), (2, 0), (4, 4), (16, 4), (32, 0)])

    def test_resolver_api_sockets_are_covered(self):
        self.assertIn("/run/systemd/resolve/io.systemd.Resolve", self.module.OFFLINE_SOCKETS)


class TestWatchdogCommands(GridctlCase):
    def test_firewall_check(self):
        self.ok("program-create", "scout", "10")
        data = self.ok("firewall-check")
        self.assertEqual(data["missing"], [])
        self.assertFalse(data["repaired"])
        self.assertEqual(self.run_ctl("firewall-check", "x")[0], 2)

    def test_resolver_sync(self):
        self.ok("program-create", "scout", "10")
        self.ok("program-create", "vault", "11")
        self.ok("program-internet", "vault", "off")
        data = self.ok("resolver-sync")
        self.assertEqual(data["offline"], 1)
        self.assertTrue(any(c.endswith("deny uids [20011]") for c in data["commands"]))
        self.assertFalse(any(c.startswith("nft") for c in data["commands"]))

    def test_wslg_display_is_never_linked_for_programs(self):
        source = GRIDCTL.read_text()
        self.assertEqual(source.count("os.symlink("), 2)
        self.assertIn('os.symlink("/dev/null", link)', source)  # the user@<uid> mask
        self.assertIn('os.symlink(target, "%s/%s" % (path, name))', source)  # fd, stdin, ... of a private /dev: DEV_LINKS
        self.assertNotIn("umount", source)  # the shared /tmp/.X11-unix is left alone now


class TestModuleHelpers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = load_module()

    def test_slug_regex_matches_spec(self):
        good = ["a", "scout", "a1", "a-b-c", "a" * 24, "x9-"]
        bad = ["", "A", "1a", "-a", "a_b", "a" * 25, "a\n", "a b", "é"]
        for slug in good:
            self.assertEqual(self.module.check_slug(slug), slug)
        for slug in bad:
            with self.assertRaises(self.module.UsageError):
                self.module.check_slug(slug)

    def test_env_validation(self):
        validate = self.module.validate_env_text
        self.assertEqual(validate("A=1\r\nB=two words\n"), "A=1\nB=two words\n")
        self.assertEqual(validate(""), "")
        self.assertEqual(validate("\n\n"), "")
        for text in ("a=1", "A", "=x", "A=1\nA=2", "HOME=/root"):
            with self.assertRaises(self.module.GridError):
                validate(text)

    def test_conf_parser_never_evaluates(self):
        with self.assertRaises(self.module.GridError):
            self.module.parse_conf_text("DISPLAY_NUM=10\n$(touch /tmp/pwned)\n", "x")
        self.assertEqual(self.module.parse_conf_text("# c\n\nA=1\nB=x=y\n", "x"), {"A": "1", "B": "x=y"})


if __name__ == "__main__":
    unittest.main()
