"""The network restriction that replaces the admin login (SPEC 4.1): gridctl's nft rules for the
UI port, what provision.sh writes to cybertron.env, and the Windows / dev scripts and docs that go
with it. Runs on macOS/Linux without root (gridctl in DRY_RUN mode, provision.sh by excerpt).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from test_vm_gridctl import GridctlCase, load_module

REPO = Path(__file__).resolve().parent.parent
VM = REPO / "vm"
WINDOWS = REPO / "windows"
BASH = shutil.which("bash")


def program(slug, uid, display, internet="on"):
    return {"slug": slug, "uid": uid, "display": display, "cdp_port": 9300 + display, "internet": internet}


class UiPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_module()

    def policy(self, **env):
        return self.m.ui_policy({"CYBERTRON_" + k.upper(): v for k, v in env.items()}, 7717)

    def test_no_login_on_a_network_address_is_restricted(self):
        ui = self.policy(bind="0.0.0.0")
        self.assertEqual((ui["auth"], ui["restricted"], ui["allow_from"]), ("none", True, []))
        ui = self.policy(bind="0.0.0.0", auth="none", allow_from="192.168.64.1, 10.0.0.0/8,10.1.2.3,fe80::1")
        self.assertEqual(ui["v4"], ["10.0.0.0/8", "192.168.64.1"])      # collapsed: nft refuses overlaps in a set
        self.assertEqual(ui["v6"], ["fe80::1"])
        self.assertEqual(ui["invalid"], [])

    def test_anything_but_the_word_password_means_no_login(self):
        for value in ("", "none", "NONE", "pasword", "off", "0"):
            self.assertEqual(self.policy(bind="0.0.0.0", auth=value)["auth"], "none", value)
            self.assertTrue(self.policy(bind="0.0.0.0", auth=value)["restricted"], value)
        self.assertEqual(self.policy(bind="0.0.0.0", auth="Password")["auth"], "password")

    def test_loopback_bind_needs_no_rules(self):
        for bind in ("127.0.0.1", "::1", "localhost", "127.0.0.53"):
            ui = self.policy(bind=bind, allow_from="10.0.0.0/8")
            self.assertTrue(ui["loopback_only"], bind)
            self.assertFalse(ui["restricted"], bind)
        # no CYBERTRON_BIND at all: the server's own default is loopback
        self.assertFalse(self.m.ui_policy({}, 7717)["restricted"])
        # anything that is not clearly loopback is treated as a network address
        for bind in ("0.0.0.0", "::", "192.168.1.5", "garbage", "127.0.0.1.evil"):
            self.assertTrue(self.policy(bind=bind)["restricted"], bind)

    def test_password_mode_is_restricted_only_with_a_list(self):
        self.assertFalse(self.policy(bind="0.0.0.0", auth="password")["restricted"])
        self.assertTrue(self.policy(bind="0.0.0.0", auth="password", allow_from="192.168.1.0/24")["restricted"])
        self.assertTrue(self.policy(bind="0.0.0.0", auth="password", allow_from="typo")["restricted"])

    def test_entries_are_validated_strictly(self):
        bad = ["192.168.1.5/24", "my-pc.local", "10.0.0.1-10.0.0.9", "fe80::1%eth0", "1.2.3", "2130706433",
               "10.0.0.0/33", "*", "0x7f.0.0.1", "10.0.0.1 accept", "10.0.0.1}", "{", "10.0.0.1/8/8"]
        ui = self.policy(bind="0.0.0.0", allow_from=",".join(bad))
        self.assertEqual(ui["invalid"], bad)
        self.assertEqual(ui["allow_from"], [])                         # an invalid entry allows nothing
        rules = self.m.build_ruleset([], 7717, ui)
        self.assertNotIn("saddr", rules)
        for item in bad:
            if len(item) > 1:
                self.assertNotIn(item, rules)

    def test_tag_follows_port_and_list(self):
        a = self.policy(bind="0.0.0.0", allow_from="10.0.0.1")
        b = self.policy(bind="0.0.0.0", allow_from="10.0.0.2")
        c = self.m.ui_policy({"CYBERTRON_BIND": "0.0.0.0", "CYBERTRON_ALLOW_FROM": "10.0.0.1"}, 7718)
        same = self.policy(bind="0.0.0.0", allow_from=" 10.0.0.1 ,10.0.0.1")
        self.assertEqual(len({a["tag"], b["tag"], c["tag"]}), 3)
        self.assertEqual(a["tag"], same["tag"])
        self.assertRegex(a["tag"], r"^ui [0-9a-f]{12}$")

    def test_summary(self):
        self.assertEqual(self.m.ui_summary(self.policy(bind="127.0.0.1")), "this machine only (bound to 127.0.0.1)")
        self.assertEqual(self.m.ui_summary(self.policy(bind="0.0.0.0", allow_from="192.168.64.1")),
                         "this machine, 192.168.64.1")
        self.assertEqual(self.m.ui_summary(self.policy(bind="0.0.0.0")), "this machine")
        self.assertIn("any address", self.m.ui_summary(self.policy(bind="0.0.0.0", auth="password")))


class UiRulesetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = load_module()

    def ui(self, allow="192.168.64.1", bind="0.0.0.0", auth="none", port=7717):
        return self.m.ui_policy({"CYBERTRON_BIND": bind, "CYBERTRON_AUTH": auth, "CYBERTRON_ALLOW_FROM": allow}, port)

    def input_chain(self, rules):
        return [line.strip() for line in rules.split("chain input {", 1)[1].splitlines()
                if line.strip() and not line.strip().startswith("#")]

    def test_port_is_closed_except_for_loopback_and_the_list(self):
        ui = self.ui("192.168.64.1,10.0.0.0/24,fd00::/8")
        chain = self.input_chain(self.m.build_ruleset([program("scout", 1001, 10)], 7717, ui))
        self.assertEqual(chain, [
            "type filter hook input priority 0; policy accept;",
            'iifname != "lo" tcp dport 5910-6255 drop',
            'iifname "lo" tcp dport 7717 accept',
            "ip saddr { 10.0.0.0/24, 192.168.64.1 } tcp dport 7717 accept",
            "ip6 saddr { fd00::/8 } tcp dport 7717 accept",
            'tcp dport 7717 drop comment "%s"' % ui["tag"],
            "}", "}",
        ])

    def test_ipv6_is_loopback_only_unless_listed(self):
        chain = self.input_chain(self.m.build_ruleset([], 7717, self.ui("192.168.64.1")))
        self.assertFalse([line for line in chain if "ip6" in line])
        # the final drop has no address family: it catches IPv6 as well
        self.assertEqual(chain[-3], 'tcp dport 7717 drop comment "%s"' % self.ui("192.168.64.1")["tag"])

    def test_empty_list_means_this_machine_only(self):
        chain = self.input_chain(self.m.build_ruleset([], 7717, self.ui("")))
        self.assertIn('iifname "lo" tcp dport 7717 accept', chain)
        self.assertFalse([line for line in chain if "saddr" in line])
        self.assertTrue([line for line in chain if line.startswith("tcp dport 7717 drop")])

    def test_unrestricted_policies_add_nothing(self):
        plain = self.m.build_ruleset([program("scout", 1001, 10)], 7717)
        for ui in (self.ui(bind="127.0.0.1"), self.ui("", auth="password"), None):
            self.assertEqual(self.m.build_ruleset([program("scout", 1001, 10)], 7717, ui), plain)

    def test_programs_stay_blocked_from_the_port(self):
        """The allow-list is about other machines. A program is a local process: its traffic comes in
        over "lo", so it is the skuid rule in the output chain that keeps it out."""
        rules = self.m.build_ruleset([program("scout", 1001, 10), program("vault", 1002, 11, "off")], 7717,
                                     self.ui("192.168.64.1"))
        self.assertIn("meta skuid { 1001, 1002 } fib daddr type local tcp dport 7717 reject with tcp reset", rules)
        # ... and from that port on any other address: a port forward on the host (NAT forwarding,
        # netsh portproxy) would hand the connection back with the host's address as its source,
        # which CYBERTRON_ALLOW_FROM lets in. In every mode and for every bind address.
        anywhere = 'meta skuid { 1001, 1002 } tcp dport 7717 reject with tcp reset comment "ui-port any"'
        self.assertIn(anywhere, rules)
        for ui in (self.ui(bind="127.0.0.1"), self.ui("", auth="password"), None):
            self.assertIn(anywhere, self.m.build_ruleset(
                [program("scout", 1001, 10), program("vault", 1002, 11, "off")], 7717, ui))
        self.assertNotIn("ui-port any", self.m.build_ruleset([], 7717, self.ui("192.168.64.1")))
        self.assertLess(rules.index("chain output"), rules.index("chain input"))
        self.assertEqual(rules.count("{"), rules.count("}"))

    def test_live_check_notices_a_changed_or_missing_ui_rule(self):
        programs = [program("b", 1001, 10)]
        ui = self.ui("192.168.64.1")
        listing = self.m.build_ruleset(programs, 7717, ui)
        missing = self.m.live_rules_missing
        self.assertEqual(missing(listing, programs, 7717, ui), [])
        self.assertEqual(missing(listing, programs, 7717), [])                      # callers that only ask about programs
        # the list was edited in cybertron.env but not loaded yet
        self.assertEqual(missing(listing, programs, 7717, self.ui("192.168.64.2")), [self.m.UI_MARK])
        # the port changed
        self.assertIn(self.m.UI_MARK, missing(listing, programs, 7717, self.ui("192.168.64.1", port=7718)))
        # a table from before this version: no UI rules at all
        old = self.m.build_ruleset(programs, 7717)
        self.assertEqual(missing(old, programs, 7717, ui), [self.m.UI_MARK])
        # the restriction was lifted (bound to loopback now) but the drop rule is still loaded
        self.assertEqual(missing(listing, programs, 7717, self.ui(bind="127.0.0.1")), [self.m.UI_MARK])
        self.assertEqual(missing(old, programs, 7717, self.ui(bind="127.0.0.1")), [])
        # nft's own formatting of the same rules
        nft_style = listing.replace("priority 0;", "priority filter;").replace("    ", "\t")
        self.assertEqual(missing(nft_style, programs, 7717, ui), [])

    def test_example_file_shows_the_ui_rules(self):
        text = (VM / "nft/cybertron.example.nft").read_text()
        ui = self.ui("192.168.64.1")
        self.assertIn('tcp dport 7717 drop comment "%s"' % ui["tag"], text)
        self.assertIn("CYBERTRON_ALLOW_FROM", text)


class GridctlAccessCommandTests(GridctlCase):
    def env(self, text):
        (self.root / "etc/cybertron/cybertron.env").write_text(text)

    def test_firewall_sync_loads_the_ui_rules_from_the_env_file(self):
        self.env("CYBERTRON_BIND=0.0.0.0\nCYBERTRON_PORT=7717\nCYBERTRON_AUTH=none\n"
                 "CYBERTRON_ALLOW_FROM=192.168.64.1,bogus\n")
        self.ok("program-create", "scout", "10")
        code, data, err = self.run_ctl("firewall-sync")
        self.assertEqual(code, 0)
        rules = data["ruleset"]
        self.assertIn("ip saddr { 192.168.64.1 } tcp dport 7717 accept", rules)
        self.assertIn("tcp dport 7717 drop comment", rules)
        self.assertIn("fib daddr type local tcp dport 7717 reject with tcp reset", rules)     # programs: unchanged
        self.assertNotIn("bogus", rules)
        self.assertIn("ignoring invalid entry 'bogus'", err)
        self.assertEqual(data["ui"]["allow_from"], ["192.168.64.1"])
        self.assertEqual(data["ui"]["invalid"], ["bogus"])
        self.assertEqual(data["ui"]["summary"], "this machine, 192.168.64.1")

    def test_wsl_style_env_has_no_ui_rules(self):
        self.env("CYBERTRON_BIND=127.0.0.1\nCYBERTRON_AUTH=none\n")
        data = self.ok("firewall-sync")
        self.assertNotIn("7717 drop", data["ruleset"])
        self.assertEqual(data["ui"]["summary"], "this machine only (bound to 127.0.0.1)")

    def test_env_file_is_parsed_not_sourced(self):
        self.env('CYBERTRON_BIND="0.0.0.0"\n# CYBERTRON_ALLOW_FROM=1.1.1.1\n'
                 "CYBERTRON_ALLOW_FROM='10.0.0.9'; flush ruleset\nCYBERTRON_AUTH=none # comment\n")
        data = self.ok("firewall-sync")
        self.assertNotIn("flush", data["ruleset"])
        self.assertNotIn("1.1.1.1", data["ruleset"])
        self.assertNotIn("10.0.0.9", data["ruleset"])            # the whole value is one invalid entry
        self.assertIn("tcp dport 7717 drop", data["ruleset"])     # and the port stays closed
        self.assertEqual(data["ui"]["auth"], "none")

    def test_access_command(self):
        self.env("CYBERTRON_BIND=0.0.0.0\nCYBERTRON_PORT=7800\nCYBERTRON_ALLOW_FROM=10.0.0.0/24\n")
        data = self.ok("access")
        self.assertEqual((data["auth"], data["bind"], data["port"], data["restricted"], data["allow_from"]),
                         ("none", "0.0.0.0", 7800, True, ["10.0.0.0/24"]))
        self.assertEqual(data["commands"], [])                    # read-only
        self.env("CYBERTRON_BIND=0.0.0.0\nCYBERTRON_AUTH=password\n")
        self.assertFalse(self.ok("access")["restricted"])

    def test_allow_from_check_command(self):
        self.assertEqual(self.ok("allow-from-check", " 10.0.0.9, 10.0.0.0/24 ,fe80::1")["allow_from"],
                         "10.0.0.0/24,fe80::1")
        self.assertEqual(self.ok("allow-from-check", "")["allow_from"], "")
        for bad in ("10.0.0.5/8", "pc.local", "10.0.0.1;reboot", "$(reboot)"):
            self.assertIn("not an IP address or CIDR", self.fails("allow-from-check", bad))
        self.fails("allow-from-check")

    def test_program_state_ignores_a_stale_ui_rule(self):
        module = load_module(self.root)
        self.assertEqual([m for m in [module.UI_MARK, "scout"] if m != module.UI_MARK], ["scout"])
        with unittest.mock.patch.object(module, "DRY", False), \
                unittest.mock.patch.object(module, "firewall_programs", lambda: [program("scout", 1001, 10)]), \
                unittest.mock.patch.object(module, "firewall_missing", lambda programs, port, everyone=None: [module.UI_MARK]):
            self.assertEqual(module.firewall_state("scout"), "ok")
        with unittest.mock.patch.object(module, "DRY", False), \
                unittest.mock.patch.object(module, "firewall_programs", lambda: [program("scout", 1001, 10)]), \
                unittest.mock.patch.object(module, "firewall_missing", lambda programs, port, everyone=None: [module.UI_MARK, "scout"]):
            self.assertEqual(module.firewall_state("scout"), "missing")


OLD_ENV = """# Cybertron control server settings (read by cybertron.service and gridctl).
CYBERTRON_BIND=0.0.0.0
CYBERTRON_PORT=7717
CYBERTRON_DATA=/var/lib/cybertron
# Extra host names the UI may be opened under (comma separated). IP addresses,
# localhost and this machine's own host name are always accepted.
#CYBERTRON_ALLOWED_HOSTS=
# Every session needs its session key (kept by the web UI in the browser's
# origin-scoped storage) in addition to the cookie, which browsers also send to
# web servers a program starts on other ports. Remove only for API clients that
# cannot send the X-Cybertron-Key header.
CYBERTRON_SESSION_KEY=required
"""

FAKE_IP = """#!/bin/sh
cat <<'ROUTES'
10.211.55.0/24 dev enp0s5 proto kernel scope link src 10.211.55.4 metric 100
172.17.0.0/16 dev docker0 proto kernel scope link src 172.17.0.1 linkdown
169.254.0.0/16 dev enp0s5 scope link metric 1000
192.168.1.0/24 dev eth1 proto kernel scope link src 192.168.1.9
8.8.8.0/24 dev eth2 proto kernel scope link src 8.8.8.1
172.32.0.0/16 dev eth3 scope link
ROUTES
"""


@unittest.skipUnless(BASH and shutil.which("awk") and shutil.which("sed"), "bash/awk/sed not available")
class ProvisionEnvFileTests(unittest.TestCase):
    """Runs the cybertron.env part of provision.sh (between the ui_access_env markers) for real,
    against a temp file, with a fake `ip` and gridctl in dry-run mode."""

    @classmethod
    def setUpClass(cls):
        text = (VM / "provision.sh").read_text()
        match = re.search(r"# >>> ui_access_env\n(.*?)# <<< ui_access_env\n", text, re.S)
        assert match, "ui_access_env markers missing in provision.sh"
        cls.block = match.group(1)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ct-prov-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / "bin").mkdir()
        ip = self.tmp / "bin" / "ip"
        ip.write_text(FAKE_IP)
        ip.chmod(0o755)
        self.env_file = self.tmp / "cybertron.env"

    def run_block(self, *, wsl=0, ssh=None, routes=True, expect=0, before="", **opts):
        settings = {"OPT_PORT": "", "OPT_BIND": "", "OPT_AUTH": "", "OPT_ALLOW_FROM": "", "OPT_ALLOW_FROM_SET": "0",
                    "OPT_ALLOW_HINT": ""}
        settings.update({k.upper(): str(v) for k, v in opts.items()})
        prelude = [
            "set -Eeuo pipefail",
            'die() { printf "DIE: %s\\n" "$*" >&2; exit 1; }',
            'warn() { printf "WARN: %s\\n" "$*" >&2; }',
            'log() { :; }',
            # GNU sed semantics for `sed -i` on the BSD sed of a macOS dev machine
            'if ! sed --version >/dev/null 2>&1; then sed() { if [ "$1" = -i ]; then shift; command sed -i "" "$@"; '
            'else command sed "$@"; fi; }; fi',
            'python3() { "%s" "$@"; }' % sys.executable,
            'SRC_DIR="%s"' % REPO, 'ENV_FILE="%s"' % self.env_file, "DATA_DIR=/var/lib/cybertron", "IS_WSL=%d" % wsl,
            # never the real /proc: on a Linux dev box the test run itself may sit in an ssh session
            'CYBERTRON_PROC="%s"' % (self.tmp / "proc"),
        ] + ['%s="%s"' % item for item in settings.items()] + [before]
        script = "\n".join(prelude) + "\n" + self.block + '\nprintf "AUTH=%s BIND=%s\\n" "$AUTH_MODE" "$BIND_ADDR"\n'
        env = {"PATH": (str(self.tmp / "bin") + os.pathsep if routes else "") + "/usr/bin:/bin:/usr/sbin:/sbin",
               "HOME": str(self.tmp), "LC_ALL": "C"}
        if ssh:
            env["SSH_CONNECTION"] = ssh
        proc = subprocess.run([BASH, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, env=env, timeout=60)
        self.assertEqual(proc.returncode, expect, proc.stdout + proc.stderr)
        self.last = proc
        return self.values()

    def values(self):
        """Active assignments of the env file (last one wins, like systemd)."""
        out = {}
        if self.env_file.exists():
            for line in self.env_file.read_text().splitlines():
                m = re.match(r"^(CYBERTRON_[A-Z_]+)=(.*)$", line)
                if m:
                    out[m.group(1)[len("CYBERTRON_"):]] = m.group(2)
        return out

    def gridctl_view(self):
        """What gridctl makes of the file that was written."""
        root = self.tmp / "root"
        (root / "etc/cybertron/programs").mkdir(parents=True, exist_ok=True)
        shutil.copy(self.env_file, root / "etc/cybertron/cybertron.env")
        proc = subprocess.run([sys.executable, str(VM / "gridctl"), "access"], stdout=subprocess.PIPE,
                              universal_newlines=True, env={"DRY_RUN": "1", "GRIDCTL_ROOT": str(root), "PATH": os.environ["PATH"]})
        return json.loads(proc.stdout)

    # -- first install ---------------------------------------------------------------------------
    def test_new_vm_over_ssh_lets_the_installing_pc_in(self):
        v = self.run_block(ssh="192.168.64.1 51234 192.168.64.5 22")
        self.assertEqual(v, {"BIND": "0.0.0.0", "PORT": "7717", "DATA": "/var/lib/cybertron", "AUTH": "none",
                             "ALLOW_FROM": "192.168.64.1"})
        self.assertNotIn("SESSION_KEY", self.env_file.read_text())
        self.assertIn("--auth password", self.env_file.read_text())     # the comment says how to get a login
        view = self.gridctl_view()
        self.assertEqual((view["restricted"], view["allow_from"]), (True, ["192.168.64.1"]))

    def test_new_vm_at_the_console_uses_the_private_subnets(self):
        v = self.run_block()
        self.assertEqual(v["ALLOW_FROM"], "10.211.55.0/24,192.168.1.0/24")       # no docker0, link-local, public
        self.assertEqual((v["AUTH"], v["BIND"]), ("none", "0.0.0.0"))

    def test_new_vm_with_nothing_to_go_by_is_closed_and_says_so(self):
        v = self.run_block(routes=False)
        self.assertEqual(v["ALLOW_FROM"], "")
        self.assertIn("reachable from this machine only", self.last.stderr)
        self.assertEqual(self.gridctl_view()["summary"], "this machine")

    def test_ssh_client_is_found_behind_sudo(self):
        """sudo resets the environment: SSH_CONNECTION is read from an ancestor's /proc entry."""
        fake_proc = "\n".join([
            'mkdir -p "$CYBERTRON_PROC/$$" "$CYBERTRON_PROC/4242" "$CYBERTRON_PROC/4243"',
            'printf "Name:\\tbash\\nPPid:\\t4242\\n" > "$CYBERTRON_PROC/$$/status"',
            'printf "PATH=/usr/bin\\0SUDO_USER=grid\\0" > "$CYBERTRON_PROC/4242/environ"',          # sudo's child
            'printf "Name:\\tsudo\\nPPid:\\t4243\\n" > "$CYBERTRON_PROC/4242/status"',
            'printf "HOME=/home/grid\\0SSH_CLIENT=10.7.7.7 50000 22\\0SSH_CONNECTION=10.7.7.7 50000 10.7.7.1 22\\0" '
            '> "$CYBERTRON_PROC/4243/environ"',                                                      # the login shell
            'printf "Name:\\tbash\\nPPid:\\t1\\n" > "$CYBERTRON_PROC/4243/status"',
        ])
        v = self.run_block(before=fake_proc)
        self.assertEqual(v["ALLOW_FROM"], "10.7.7.7")

    def test_ssh_from_the_vm_itself_is_not_a_client(self):
        self.assertEqual(self.run_block(ssh="127.0.0.1 1 127.0.0.1 22")["ALLOW_FROM"], "10.211.55.0/24,192.168.1.0/24")
        self.env_file.unlink()
        self.assertEqual(self.run_block(ssh="fe80::1%eth0 5 fe80::2%eth0 22")["ALLOW_FROM"], "fe80::1")
        self.env_file.unlink()
        self.assertEqual(self.run_block(ssh="::ffff:10.0.2.2 5 ::ffff:10.0.2.15 22")["ALLOW_FROM"], "10.0.2.2")

    def test_new_wsl_install_binds_to_loopback(self):
        v = self.run_block(wsl=1, ssh="192.168.64.1 5 192.168.64.5 22")
        self.assertEqual((v["AUTH"], v["BIND"]), ("none", "127.0.0.1"))
        self.assertNotIn("ALLOW_FROM", v)
        self.assertIn("#CYBERTRON_ALLOW_FROM=", self.env_file.read_text())
        self.assertEqual(self.gridctl_view()["summary"], "this machine only (bound to 127.0.0.1)")

    def test_explicit_options_win(self):
        v = self.run_block(ssh="192.168.64.1 5 192.168.64.5 22", opt_allow_from="10.9.9.9,10.9.0.0/16",
                           opt_allow_from_set=1, opt_bind="192.168.64.5", opt_port="7800")
        self.assertEqual((v["ALLOW_FROM"], v["BIND"], v["PORT"]), ("10.9.0.0/16", "192.168.64.5", "7800"))
        self.env_file.unlink()
        v = self.run_block(ssh="192.168.64.1 5 192.168.64.5 22", opt_allow_hint="192.168.64.77")
        self.assertEqual(v["ALLOW_FROM"], "192.168.64.77")           # the installer's hint beats detection
        self.env_file.unlink()
        v = self.run_block(opt_allow_from="", opt_allow_from_set=1)
        self.assertEqual(v["ALLOW_FROM"], "")                        # "" = this machine only

    def test_invalid_allow_from_stops_provisioning(self):
        self.run_block(opt_allow_from="192.168.1.5/24", opt_allow_from_set=1, expect=1)
        self.assertIn("invalid address list", self.last.stderr)
        self.assertFalse(self.env_file.exists())

    def test_password_mode_install(self):
        v = self.run_block(ssh="192.168.64.1 5 192.168.64.5 22", opt_auth="password")
        self.assertEqual((v["AUTH"], v["SESSION_KEY"], v["BIND"]), ("password", "required", "0.0.0.0"))
        self.assertNotIn("ALLOW_FROM", v)                            # the password is the protection
        self.assertFalse(self.gridctl_view()["restricted"])

    # -- re-provisioning -------------------------------------------------------------------------
    def test_rerun_never_touches_an_existing_list(self):
        self.run_block(ssh="192.168.64.1 5 192.168.64.5 22")
        before = self.env_file.read_text()
        v = self.run_block(ssh="10.0.0.99 5 192.168.64.5 22", opt_allow_hint="10.0.0.98")
        self.assertEqual(v["ALLOW_FROM"], "192.168.64.1")
        self.assertEqual(self.env_file.read_text(), before)           # idempotent, byte for byte
        # an operator's empty list is a choice too
        self.env_file.write_text(before.replace("CYBERTRON_ALLOW_FROM=192.168.64.1", "CYBERTRON_ALLOW_FROM="))
        self.assertEqual(self.run_block(ssh="10.0.0.99 5 192.168.64.5 22")["ALLOW_FROM"], "")
        # only --allow-from replaces it
        v = self.run_block(opt_allow_from="10.0.0.99", opt_allow_from_set=1)
        self.assertEqual(v["ALLOW_FROM"], "10.0.0.99")
        self.assertEqual(self.env_file.read_text().count("CYBERTRON_ALLOW_FROM="), 1)

    def test_upgrade_of_a_password_install_on_a_vm(self):
        self.env_file.write_text(OLD_ENV)
        v = self.run_block(ssh="192.168.64.1 5 192.168.64.5 22")
        self.assertEqual(v, {"BIND": "0.0.0.0", "PORT": "7717", "DATA": "/var/lib/cybertron", "AUTH": "none",
                             "ALLOW_FROM": "192.168.64.1"})
        text = self.env_file.read_text()
        self.assertNotIn("SESSION_KEY", text)
        self.assertNotIn("X-Cybertron-Key", text)                      # its comment went with it
        self.assertIn("#CYBERTRON_ALLOWED_HOSTS=", text)
        again = self.run_block(ssh="192.168.64.1 5 192.168.64.5 22")
        self.assertEqual((again, self.env_file.read_text()), (v, text))

    def test_upgrade_of_a_password_install_on_wsl_moves_to_loopback(self):
        self.env_file.write_text(OLD_ENV)
        v = self.run_block(wsl=1)
        self.assertEqual((v["AUTH"], v["BIND"]), ("none", "127.0.0.1"))
        self.assertNotIn("SESSION_KEY", v)
        self.assertNotIn("ALLOW_FROM", v)

    def test_upgrade_can_keep_the_password(self):
        self.env_file.write_text(OLD_ENV)
        v = self.run_block(wsl=1, opt_auth="password")
        self.assertEqual((v["AUTH"], v["BIND"], v["SESSION_KEY"]), ("password", "0.0.0.0", "required"))
        self.assertEqual(self.env_file.read_text().count("CYBERTRON_SESSION_KEY=required"), 1)
        # a later plain run keeps that choice
        v = self.run_block(wsl=1)
        self.assertEqual((v["AUTH"], v["SESSION_KEY"]), ("password", "required"))

    def test_switching_modes_later(self):
        self.run_block(ssh="192.168.64.1 5 192.168.64.5 22")
        v = self.run_block(opt_auth="password")
        self.assertEqual((v["AUTH"], v["SESSION_KEY"], v["ALLOW_FROM"]), ("password", "required", "192.168.64.1"))
        v = self.run_block(opt_auth="none")
        self.assertEqual(v["AUTH"], "none")
        self.assertNotIn("SESSION_KEY", v)
        self.assertEqual(v["ALLOW_FROM"], "192.168.64.1")

    def test_a_broken_auth_value_stops_provisioning(self):
        self.env_file.write_text(OLD_ENV + "CYBERTRON_AUTH=pasword\n")
        self.run_block(expect=1)
        self.assertIn("CYBERTRON_AUTH", self.last.stderr)


class ProvisionTextTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = (VM / "provision.sh").read_text()

    def test_options_are_documented_and_parsed(self):
        for needle in ("#   --auth MODE", "#   --allow-from LIST", "--auth) OPT_AUTH=", "--allow-from) ",
                       "--allow-from-default) ", 'die "--auth must be none or password"'):
            self.assertIn(needle, self.text)
        if BASH:
            proc = subprocess.run([BASH, str(VM / "provision.sh"), "--help"], stdout=subprocess.PIPE,
                                  universal_newlines=True)
            self.assertIn("--allow-from LIST", proc.stdout)
            for args in (["--auth", "maybe"], ["--allow-from", "my-pc.local"], ["--allow-from", "1.2.3.4;reboot"]):
                proc = subprocess.run([BASH, str(VM / "provision.sh")] + args, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, universal_newlines=True)
                self.assertEqual(proc.returncode, 1, args)

    def test_setup_token_only_exists_with_a_password(self):
        token = self.text.index('if [ ! -s "$ETC_DIR/setup-token" ]; then')
        guard = self.text.rindex('if [ "$AUTH_MODE" = password ]; then', 0, token)
        self.assertNotIn("\nfi\n", self.text[guard:token])
        report = self.text[self.text.index("# 5. report"):]
        none_part = report[report.index('if [ "$AUTH_MODE" = none ]; then'):report.index("\nelse\n")]
        self.assertNotIn("setup-token", none_part)
        self.assertIn("UI reachable from:", none_part)
        self.assertIn("full control of the programs", none_part)
        self.assertIn("--auth password", none_part)

    def test_ssh_client_survives_sudo(self):
        """sudo's env_reset drops SSH_CONNECTION: provision.sh reads it from its ancestors."""
        self.assertIn('"$proc/$pid/environ"', self.text)
        self.assertIn('proc="${CYBERTRON_PROC:-/proc}"', self.text)
        self.assertIn("SSH_CONNECTION", self.text)
        dev = (REPO / "scripts/dev-parallels.sh").read_text()
        self.assertIn('--allow-from-default \\"\\${SSH_CLIENT%% *}\\"', dev)

    def test_firewall_is_loaded_before_the_server_starts(self):
        self.assertLess(self.text.index("systemctl restart cybertron-firewall.service"),
                        self.text.index("systemctl restart cybertron.service"))
        unit = (VM / "systemd/cybertron.service").read_text()
        self.assertIn("After=network.target cybertron-firewall.service", unit)


class WindowsAndDocsTests(unittest.TestCase):
    def read(self, rel):
        return (REPO / rel).read_text(encoding="utf-8")

    def test_launcher_never_fetches_a_token_without_a_login(self):
        text = self.read("windows/Start-Cybertron.ps1")
        self.assertIn("function Get-AuthMode($Auth)", text)
        main = text[text.index("$authMode = Get-AuthMode $ready.auth"):]
        none_branch = main[main.index("if ($authMode -eq 'none') {"):main.index("elseif ($setupRequired -or $ShowToken)")]
        self.assertNotIn("Show-SetupToken", none_branch)
        self.assertNotIn("setup-token", none_branch)
        self.assertIn("Cybertron has no login", none_branch)
        self.assertEqual(text.count("Show-SetupToken $config"), 1)
        self.assertIn("CYBERTRON_ALLOW_FROM", text)                    # the failure help explains the allow-list

    def test_installer_never_fetches_a_token(self):
        text = self.read("windows/Install-Cybertron.ps1")
        self.assertNotIn("setup-token", text)
        self.assertNotIn("Setup token", text)
        self.assertNotIn("token = ''", text)
        self.assertIn("Login:        none", text)
        self.assertNotIn("setup-token", self.read("windows/tests/Test-InstallFlow.ps1"))

    def test_ssh_install_hands_the_pc_address_to_provision(self):
        text = self.read("windows/Install-Cybertron.ps1")
        self.assertIn("return '--allow-from-default=${SSH_CLIENT%% *}'", text)
        self.assertIn("return '--allow-from=${SSH_CLIENT%% *}'", text)
        self.assertIn("' + $allowOption + ' '", text)
        self.assertIn("[string]$AllowFrom = ''", text)
        self.assertIn("$AllowFromPattern = '^[0-9A-Fa-f:./,]+$'", text)
        # the WSL path passes nothing extra (it listens on loopback)
        start = text.index("function Install-ViaWsl")
        self.assertNotIn("allowOption", text[start:text.index("function Install-ViaSsh")])
        # ... and provision.sh understands the "=value" form
        provision = self.read("vm/provision.sh")
        self.assertIn("--allow-from-default=*) ", provision)
        self.assertIn("--allow-from=*) ", provision)

    def test_powershell_files_stay_ascii(self):
        for path in sorted(WINDOWS.rglob("*.ps1")):
            data = path.read_bytes()
            self.assertTrue(all(b < 128 for b in data), path.name)

    def test_docs_state_the_model_and_the_residual_risk(self):
        readme = self.read("README.md")
        section = " ".join(readme[readme.index("## Security model"):].split())      # ignore line wrapping
        for needle in ("CYBERTRON_AUTH", "CYBERTRON_ALLOW_FROM", "no login", "full control", "--auth password",
                       "any local process", "gridctl access"):
            self.assertIn(needle, section, needle)
        spec = self.read("SPEC.md")
        auth = " ".join(spec[spec.index("### 4.1 Auth"):spec.index("### 4.2")].split())
        for needle in ('CYBERTRON_AUTH', '"auth":"none"', "CYBERTRON_ALLOW_FROM", "X-Cybertron: 1", "Origin", "409"):
            self.assertIn(needle, auth, needle)
        self.assertIn("No login by default", spec[spec.index("## Deviations"):])
        windows = self.read("windows/README.md")
        self.assertIn("no login", windows)
        self.assertIn("-AllowFrom", windows)

    def test_smoke_script_needs_no_password(self):
        sys.path.insert(0, str(REPO / "scripts"))
        import e2e_smoke
        args = e2e_smoke.parse_args(["--base", "http://127.0.0.1:7717"])
        self.assertEqual((args.password, args.setup_token), ("", ""))
        source = self.read("scripts/e2e_smoke.py")
        self.assertIn('if self.auth_mode == "none":', source)
        makefile = self.read("Makefile")
        self.assertIn("AUTH ?= none", makefile)
        self.assertIn("CYBERTRON_AUTH=$(AUTH)", makefile)


if __name__ == "__main__":
    unittest.main()
