"""Local network access (SPEC Deviations "Local network"): the entry rules of the server
(cybertron_common.localnet) and of gridctl agree, gridctl's program-localnet command and the
program_lan chain, and the API that stores a program's list."""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_foundation_api import ApiCase  # noqa: E402
from test_vm_gridctl import GridctlCase, program, load_module  # noqa: E402

from cybertron_common import localnet  # noqa: E402

GOOD = {
    "192.168.1.20": "192.168.1.20",
    " 192.168.1.20 ": "192.168.1.20",
    "192.168.1.20/32": "192.168.1.20",
    "192.168.1.0/24": "192.168.1.0/24",
    "192.168.1.20:8080": "192.168.1.20:8080",
    "192.168.1.0/24:631": "192.168.1.0/24:631",
    "10.0.0.0/8": "10.0.0.0/8",
    "172.16.5.4": "172.16.5.4",
    "100.100.100.100:53": "100.100.100.100:53",
    "169.254.169.254": "169.254.169.254",
    "224.0.0.251:5353": "224.0.0.251:5353",
    "255.255.255.255": "255.255.255.255",
    "fd00::5": "fd00::5",
    "FD00::5": "fd00::5",
    "fd00::/64": "fd00::/64",
    "[fd00::5]:22": "[fd00::5]:22",
    "[fd00::/64]:22": "[fd00::/64]:22",
    "[fd00::5]": "fd00::5",
    "fe80::1": "fe80::1",
    "ff02::fb": "ff02::fb",
}
BAD = [
    "", "nas.local", "8.8.8.8", "1.1.1.1:53", "0.0.0.0", "0.0.0.0/0", "0.1.2.3", "127.0.0.1", "127.0.0.1:8080",
    "::1", "::", "::/0", "2001:db8::1", "192.168.1.5/24", "10.0.0.0/7", "224.0.0.0/4", "fc00::/7", "fd00::/16",
    "192.168.1.20:0", "192.168.1.20:65536", "192.168.1.20:080", "192.168.1.20:11434", "192.168.1.20:7717",
    "[fd00::5]:11434", "fd00::5:22x", "192.168.1.300", "192.168.1", "192.168.1.20:", ":8080", "[192.168.1.20]:80",
    "192.168.1.20-30", "192.168.1.20;id", "192.168.1.20 10.0.0.1", "fe80::1%eth0", "::ffff:192.168.1.1",
    "192.168.1.20:8080:9", "1234",
]


class EntryRules(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gridctl = load_module()

    def test_good_entries_and_their_canonical_text(self):
        for raw, text in GOOD.items():
            net, port = localnet.parse_entry(raw, (7717,))
            self.assertEqual(localnet.entry_text(net, port), text, raw)
            self.assertEqual(self.gridctl.localnet_text(*self.gridctl.parse_localnet_entry(raw, (7717,))), text, raw)

    def test_bad_entries_are_refused_by_both(self):
        for raw in BAD:
            with self.assertRaises(localnet.LocalNetError, msg=raw):
                localnet.parse_entry(raw, (7717,))
            with self.assertRaises(ValueError, msg=raw):
                self.gridctl.parse_localnet_entry(raw, (7717,))

    def test_both_block_the_same_ranges(self):
        self.assertEqual(localnet.BLOCKED_V4, self.gridctl.LAN_BLOCKED_V4)
        self.assertEqual(localnet.BLOCKED_V6, self.gridctl.LAN_BLOCKED_V6)
        self.assertEqual(localnet.MAX_ENTRIES, self.gridctl.LAN_MAX_ENTRIES)
        self.assertEqual(localnet.LOCAL_LLM_PORT, self.gridctl.LOCAL_LLM_PORT)

    def test_messages_say_what_is_wrong(self):
        cases = {"192.168.1.5/24": "192.168.1.0/24", "8.8.8.8": "not a local network address",
                 "127.0.0.1": "loopback", "10.0.0.0/7": "not a local network", "224.0.0.0/4": "too wide",
                 "192.168.1.1:11434": "local model port", "192.168.1.1:7717": "Cybertron itself",
                 "0.0.0.0": "this machine itself"}
        for raw, words in cases.items():
            with self.assertRaises(localnet.LocalNetError) as caught:
                localnet.parse_entry(raw, (7717,))
            self.assertIn(words, str(caught.exception), raw)

    def test_clean_list(self):
        self.assertEqual(localnet.clean_list(None), [])
        self.assertEqual(localnet.clean_list([]), [])
        self.assertEqual(localnet.clean_list(["192.168.1.20", "192.168.1.20/32", " 10.1.0.0/16:80 "]),
                         ["192.168.1.20", "10.1.0.0/16:80"])
        self.assertEqual(localnet.clean_list("192.168.1.20, fd00::1\n10.0.0.1"), ["192.168.1.20", "fd00::1", "10.0.0.1"])
        with self.assertRaises(localnet.LocalNetError):
            localnet.clean_list(["192.168.1.%d" % n for n in range(17)])
        with self.assertRaises(localnet.LocalNetError):
            localnet.clean_list([5])
        with self.assertRaises(localnet.LocalNetError):
            localnet.clean_list({"a": 1})
        self.assertEqual(len(localnet.clean_list(["192.168.1.%d" % n for n in range(16)])), 16)


class ProgramLocalnetCommand(GridctlCase):
    def setUp(self):
        super().setUp()
        self.ok("program-create", "scout", "10")
        self.ok("program-create", "vault", "11")

    def rules(self):
        return self.ok("firewall-sync")["ruleset"]

    def test_set_show_and_clear(self):
        data = self.ok("program-localnet", "scout", stdin="192.168.1.20:8080\n10.8.0.0/16, [fd00::5]:22\n")
        self.assertEqual(data["localnet"], ["192.168.1.20:8080", "10.8.0.0/16", "[fd00::5]:22"])
        self.assertEqual(self.conf("scout")["LOCALNET"], "192.168.1.20:8080,10.8.0.0/16,[fd00::5]:22")
        self.assertIn("nft -f -", data["commands"])
        self.assertEqual(self.ok("program-status", "scout")["localnet"], ["192.168.1.20:8080", "10.8.0.0/16", "[fd00::5]:22"])
        rules = self.rules()
        self.assertIn('meta skuid 20010 ip daddr 192.168.1.20 meta l4proto { tcp, udp } th dport 8080 return '
                      'comment "lan scout"', rules)
        self.assertIn('meta skuid 20010 ip daddr 10.8.0.0/16 return comment "lan scout"', rules)
        self.assertIn('meta skuid 20010 ip6 daddr fd00::5 meta l4proto { tcp, udp } th dport 22 return', rules)
        self.assertNotIn("skuid 20011 ip", rules)       # the other program gets no exception
        # settings survive a re-run of program-create and a change of the internet switch
        self.ok("program-create", "scout", "10")
        self.ok("program-internet", "scout", "off")
        self.assertEqual(self.conf("scout")["LOCALNET"], "192.168.1.20:8080,10.8.0.0/16,[fd00::5]:22")
        self.ok("program-localnet", "scout", stdin="")
        self.assertNotIn("LOCALNET", self.conf("scout"))
        self.assertNotIn('"lan scout"', self.rules())

    def test_invalid_lists_change_nothing(self):
        self.ok("program-localnet", "scout", stdin="192.168.1.20\n")
        for text in ("8.8.8.8\n", "192.168.1.20\n127.0.0.1\n", "192.168.1.1:7717", "10.0.0.0/7",
                     "\n".join("10.0.0.%d" % n for n in range(17)), "x" * 5000, "192.168.1.\xe9"):
            code, data, _ = self.run_ctl("program-localnet", "scout", stdin=text)
            self.assertEqual(code, 2, text[:40])
            self.assertEqual(self.conf("scout")["LOCALNET"], "192.168.1.20")
        self.assertEqual(self.run_ctl("program-localnet", "ghost", stdin="")[0], 1)
        self.assertEqual(self.run_ctl("program-localnet", "Scout", stdin="")[0], 2)
        self.assertEqual(self.run_ctl("program-localnet", "scout", "x", stdin="")[0], 2)

    def test_custom_server_port_is_refused(self):
        (self.root / "etc/cybertron/cybertron.env").write_text("CYBERTRON_PORT=8123\n")
        self.assertEqual(self.run_ctl("program-localnet", "scout", stdin="192.168.1.2:8123")[0], 2)
        self.ok("program-localnet", "scout", stdin="192.168.1.2:7717")

    def test_a_bad_entry_in_the_conf_file_allows_nothing_and_keeps_the_program(self):
        path = self.root / "etc/cybertron/programs/scout.conf"
        path.write_text(path.read_text() + "LOCALNET=8.8.8.8,0.0.0.0/0,192.168.1.20,junk\n")
        data = self.ok("firewall-sync")
        self.assertEqual(data["programs"], 2)
        self.assertIn('meta skuid 20010 ip daddr 192.168.1.20 return comment "lan scout"', data["ruleset"])
        self.assertNotIn("8.8.8.8", data["ruleset"])
        self.assertNotIn("0.0.0.0/0", data["ruleset"])
        self.assertIn("meta skuid { 20010, 20011 } jump program_lan", data["ruleset"])

    def test_every_program_jumps_to_the_lan_chain_last(self):
        self.ok("program-internet", "vault", "off")
        rules = self.rules()
        output = rules.split("chain output {", 1)[1].split("}\n    chain", 1)[0]
        last = [line.strip() for line in output.splitlines() if line.strip() and not line.strip().startswith("#")][-1]
        self.assertEqual(last, "meta skuid { 20010, 20011 } jump program_lan")
        lan = rules.split("chain program_lan {", 1)[1].split("}\n    chain input", 1)[0]
        self.assertLess(lan.index("fib daddr type local return"), lan.index("reject"))
        for net in localnet.BLOCKED_V4 + localnet.BLOCKED_V6:
            self.assertIn(net, lan)
        self.assertIn("meta l4proto tcp reject with tcp reset", lan)

    def test_create_with_internet_off(self):
        data = self.ok("program-create", "quiet", "12", "off")
        self.assertEqual((data["internet"], self.conf("quiet")["INTERNET"]), ("off", "off"))
        # the conf is written before the units start
        commands = data["commands"]
        write = next(i for i, c in enumerate(commands) if c.startswith("write") and c.endswith("quiet.conf (mode 0644)"))
        self.assertLess(write, commands.index("systemctl start cybertron-desktop@quiet.service"))
        self.assertEqual(self.run_ctl("program-create", "other", "13", "maybe")[0], 2)
        self.assertEqual(self.ok("program-create", "quiet", "12")["internet"], "off")       # kept on a re-run
        self.assertEqual(self.ok("program-create", "quiet", "12", "on")["internet"], "on")


class Nameservers(GridctlCase):
    def test_private_nameservers_stay_reachable_on_port_53(self):
        (self.root / "etc").mkdir(exist_ok=True)
        (self.root / "etc/resolv.conf").write_text(
            "# WSL\nnameserver 10.255.255.254\nnameserver 127.0.0.53\nnameserver 8.8.8.8\n"
            "nameserver fe80::1%eth0\nnameserver not-an-ip\nnameserver 10.0.0.1; flush ruleset\noptions edns0\n")
        (self.root / "run/systemd/resolve").mkdir(parents=True)
        (self.root / "run/systemd/resolve/resolv.conf").write_text("nameserver 192.168.5.3\nnameserver 10.255.255.254\n")
        module = load_module(self.root)
        self.assertEqual(module.resolver_addresses(), ["10.255.255.254", "192.168.5.3", "fe80::1"])
        self.ok("program-create", "scout", "10")
        rules = self.ok("firewall-sync")["ruleset"]
        self.assertIn("ip daddr { 10.255.255.254, 192.168.5.3 } meta l4proto { tcp, udp } th dport 53 return", rules)
        self.assertIn("ip6 daddr { fe80::1 } meta l4proto { tcp, udp } th dport 53 return", rules)
        self.assertNotIn("flush", rules)
        self.assertNotIn("8.8.8.8", rules)

    def test_a_nameserver_on_an_attached_network(self):
        (self.root / "etc").mkdir(exist_ok=True)
        (self.root / "etc/resolv.conf").write_text("nameserver 2001:db8:1:2::1\nnameserver 2001:4860:4860::8888\n")
        module = load_module(self.root)
        self.assertEqual(module.resolver_addresses(), [])
        self.assertEqual(module.resolver_addresses(["2001:db8:1:2::/64"]), ["2001:db8:1:2::1"])

    def test_no_resolv_conf(self):
        module = load_module(self.root)
        self.assertEqual(module.resolver_addresses(), [])


class LiveLanCheck(unittest.TestCase):
    """The digest on the program_lan chain: a changed list or new DNS servers reload the table."""

    @classmethod
    def setUpClass(cls):
        cls.module = load_module()

    def test_digest(self):
        m = self.module
        a = [program("b", 1001, 10)]
        listed = [dict(program("b", 1001, 10), localnet=[m.parse_localnet_entry("192.168.1.2")])]
        self.assertEqual(m.lan_tag(a, []), m.lan_tag(a + [program("c", 1002, 11)], []))   # a program without a list
        self.assertNotEqual(m.lan_tag(a, []), m.lan_tag(listed, []))
        self.assertNotEqual(m.lan_tag(a, []), m.lan_tag(a, ["10.255.255.254"]))
        rules = m.build_ruleset(listed, 7717, None, ["10.255.255.254"])
        self.assertEqual(m.live_rules_missing(rules, listed, 7717, None, ["10.255.255.254"]), [])
        self.assertEqual(m.live_rules_missing(rules, listed, 7717, None, ["10.255.255.1"]), ["b"])
        self.assertEqual(m.live_rules_missing(rules, a, 7717, None, ["10.255.255.254"]), ["b"])
        no_jump = "\n".join(line for line in rules.splitlines() if "jump program_lan" not in line)
        self.assertEqual(m.live_rules_missing(no_jump, listed, 7717, None, ["10.255.255.254"]), ["b"])
        # firewall_state() checks one program against the digest of all of them
        both = listed + [program("c", 1002, 11)]
        rules = m.build_ruleset(both, 7717)
        self.assertEqual(m.live_rules_missing(rules, [both[1]], 7717, None, [], everyone=both), [])
        self.assertEqual(m.live_rules_missing(rules, [both[1]], 7717, None, []), ["c"])     # hence `everyone`


class AttachedNetworks(unittest.TestCase):
    """Networks the VM is attached to directly are blocked too: a home network's global IPv6
    prefix (WSL mirrored networking, a bridged VM) is the LAN even though it is not private."""

    @classmethod
    def setUpClass(cls):
        cls.module = load_module()

    # `ip -j -4 route` + `ip -j -6 route` of a VM on a home network with ISP IPv6
    ROUTES = [
        {"dst": "default", "gateway": "192.168.1.1", "dev": "eth0", "protocol": "dhcp"},
        {"dst": "192.168.1.0/24", "dev": "eth0", "protocol": "kernel", "scope": "link", "prefsrc": "192.168.1.50"},
        {"dst": "203.0.113.0/28", "dev": "eth1", "protocol": "kernel", "scope": "link"},
        {"dst": "198.51.100.0/24", "gateway": "203.0.113.1", "dev": "eth1"},
        {"dst": "2001:db8:1:2::/64", "dev": "eth0", "protocol": "ra", "metric": 100},
        {"dst": "2001:db8:1:2::/64", "dev": "eth0", "protocol": "kernel"},
        {"dst": "fe80::/64", "dev": "eth0", "protocol": "kernel"},
        {"dst": "default", "gateway": "fe80::1", "dev": "eth0", "protocol": "ra"},
        {"dst": "2001:db8::/32", "dev": "eth0"},                       # wider than a /48: never
        {"dst": "10.0.0.0/8", "dev": "wg0"},
        {"dst": "127.0.0.0/8", "dev": "lo", "type": "local"},
        {"dst": "2001:db8:9::/64", "dev": "eth0", "type": "unreachable"},
        "garbage", {"dst": "nonsense", "dev": "eth0"},
    ]

    def test_onlink_from_routes(self):
        self.assertEqual(self.module.onlink_from_routes(self.ROUTES), ["203.0.113.0/28", "2001:db8:1:2::/64"])
        self.assertEqual(self.module.onlink_from_routes(None), [])

    def test_attached_networks_are_rejected_and_part_of_the_digest(self):
        m = self.module
        programs = [program("b", 1001, 10)]
        onlink = m.onlink_from_routes(self.ROUTES)
        rules = m.build_ruleset(programs, 7717, None, [], onlink)
        chain = rules[rules.index("chain program_lan"):]
        reject6 = next(line for line in chain.splitlines() if line.strip().startswith("ip6 daddr") and "reject comment" in line)
        self.assertIn("2001:db8:1:2::/64", reject6)
        self.assertIn("64:ff9b::c0a8:0/112", reject6)                  # NAT64 to 192.168/16
        reject4 = next(line for line in chain.splitlines() if line.strip().startswith("ip daddr") and "tcp reset" in line)
        self.assertIn("203.0.113.0/28", reject4)
        # the VM's own address still comes first
        self.assertLess(chain.index("fib daddr type local return"), chain.index("2001:db8:1:2::/64"))
        # a new network (or none) is noticed by firewall-check
        self.assertEqual(m.live_rules_missing(rules, programs, 7717, None, [], onlink=onlink), [])
        self.assertEqual(m.live_rules_missing(rules, programs, 7717, None, [], onlink=[]), ["b"])
        self.assertEqual(m.live_rules_missing(rules, programs, 7717, None, [], onlink=["2001:db8:1:3::/64"]), ["b"])

    def test_nat64_of_private_ranges_is_blocked_but_not_nat64_of_the_internet(self):
        import ipaddress
        blocked = [ipaddress.ip_network(n) for n in localnet.BLOCKED_V6]

        def nat64(v4):
            return ipaddress.ip_address(int(ipaddress.ip_address("64:ff9b::")) + int(ipaddress.ip_address(v4)))
        for v4 in ("192.168.1.1", "10.1.2.3", "172.16.0.9", "169.254.169.254", "100.64.0.1", "127.0.0.1", "224.0.0.251"):
            self.assertTrue(any(nat64(v4) in n for n in blocked), v4)
        for v4 in ("93.184.216.34", "8.8.8.8", "172.32.0.1"):
            self.assertFalse(any(nat64(v4) in n for n in blocked), v4)
        self.assertEqual(localnet.parse_entry("64:ff9b::c0a8:114")[0], ipaddress.ip_network("64:ff9b::c0a8:114/128"))


class ApiLocalNetwork(ApiCase):
    async def test_store_validate_and_audit(self):
        made = await self.h.make_program()
        self.assertEqual(made["local_network"], [])
        url = "/api/programs/%d" % made["id"]
        out = await self.call("PUT", url, {"local_network": ["192.168.1.20:8080", "192.168.1.20:8080", "fd00::/64"]})
        self.assertEqual(out["program"]["local_network"], ["192.168.1.20:8080", "fd00::/64"])
        calls = self.h.ctx.gridctl.backend.calls
        self.assertIn(("program-localnet", made["slug"]), calls)
        self.assertEqual(self.h.ctx.gridctl.backend.programs[made["slug"]]["localnet"], ["192.168.1.20:8080", "fd00::/64"])
        audit = [e for e in (await self.call("GET", "/api/audit"))["entries"] if e["action"] == "program.local_network"]
        self.assertEqual(len(audit), 1)
        self.assertIn("192.168.1.20:8080", audit[0]["detail"])
        # unchanged: no gridctl call, no audit entry
        n = len(calls)
        await self.call("PUT", url, {"local_network": ["192.168.1.20:8080", "fd00::/64"]})
        self.assertEqual([c for c in calls[n:] if c[0] == "program-localnet"], [])
        for bad in (["8.8.8.8"], ["192.168.1.1:7717"], ["192.168.1.1:11434"], "nope", [1], ["0.0.0.0/0"],
                    ["10.0.0.%d" % n for n in range(17)]):
            err = await self.call("PUT", url, {"local_network": bad}, expect=400)
            self.assertIn("Local network access", err["error"])
        self.assertEqual((await self.call("GET", url))["program"]["local_network"], ["192.168.1.20:8080", "fd00::/64"])
        out = await self.call("PUT", url, {"local_network": []})
        self.assertEqual(out["program"]["local_network"], [])
        self.assertIsNone(self.h.ctx.db.one("SELECT local_network FROM programs WHERE id=?", (made["id"],))["local_network"])

    async def test_gridctl_failure_keeps_the_old_list(self):
        made = await self.h.make_program()
        url = "/api/programs/%d" % made["id"]
        self.h.ctx.gridctl.backend.fail["program-localnet"] = "nft refused"
        err = await self.call("PUT", url, {"local_network": ["192.168.1.20"]}, expect=502)
        self.assertIn("nft refused", err["error"])
        self.assertEqual((await self.call("GET", url))["program"]["local_network"], [])

    async def test_new_program_without_internet(self):
        await self.h.make_provider()
        out = await self.call("POST", "/api/programs", {"name": "Quiet", "allow_internet": False}, expect=201)
        self.assertFalse(out["program"]["allow_internet"])
        self.assertIn(("program-create", "quiet", "10", "off"), self.h.ctx.gridctl.backend.calls)
        self.assertFalse(self.h.ctx.gridctl.backend.programs["quiet"]["internet"])
        out = await self.call("POST", "/api/programs", {"name": "Loud"}, expect=201)
        self.assertTrue(out["program"]["allow_internet"])
        self.assertIn(("program-create", "loud", "11"), self.h.ctx.gridctl.backend.calls)


class Migration(unittest.TestCase):
    def test_old_database_gains_the_column_and_every_program_starts_closed(self):
        import sqlite3
        import tempfile

        from cybertron import serialize
        from cybertron.db import Database
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "grid.db")
            conn = sqlite3.connect(path)
            conn.execute("CREATE TABLE programs(id INTEGER PRIMARY KEY, slug TEXT UNIQUE, name TEXT, allow_internet INTEGER)")
            conn.execute("INSERT INTO programs(slug, name, allow_internet) VALUES('old', 'Old', 1)")
            conn.commit()
            conn.close()
            db = Database(path)
            try:
                row = db.one("SELECT * FROM programs WHERE slug='old'")
                self.assertIn("local_network", row)
                self.assertEqual(serialize.local_network(row), [])
            finally:
                db.close()
