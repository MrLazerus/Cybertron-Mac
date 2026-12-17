"""portguard: a loopback model server whose listening socket a program account owns is refused
before anything is sent to it (the program units' SocketBindDeny= is a no-op on Ubuntu 24.04)."""
from __future__ import annotations

import asyncio
import grp
import os
import pwd
import tempfile
import unittest
from unittest import mock

from cybertron import llm, portguard

HEADER = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
# 127.0.0.1:11434 LISTEN uid 1000; 0.0.0.0:22 LISTEN uid 0; 127.0.0.1:11434 ESTABLISHED uid 999
TCP4 = HEADER + (
    "   0: 0100007F:2CAA 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 1 1 0 100 0 0 10 0\n"
    "   1: 00000000:0016 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 2 1 0 100 0 0 10 0\n"
    "   2: 0100007F:2CAA 0100007F:D431 01 00000000:00000000 00:00000000 00000000   999        0 3 1 0 100 0 0 10 0\n"
    "   3: garbage\n")
# [::]:8080 LISTEN uid 1001
TCP6 = HEADER + (
    "   0: 00000000000000000000000000000000:1F90 00000000000000000000000000000000:0000 0A "
    "00000000:00000000 00:00000000 00000000  1001        0 4 1 0 100 0 0 10 0\n")


def fake_pw(uid):
    names = {0: "root", 999: "cybertron", 1000: "program-alpha", 1001: "program-beta", 1002: "program-imposter"}
    if uid not in names:
        raise KeyError(uid)
    return pwd.struct_passwd((names[uid], "x", uid, uid, "", "/", "/bin/sh"))


def fake_gr(name):
    if name != "cybertron-programs":
        raise KeyError(name)
    return grp.struct_group(("cybertron-programs", "x", 988, ["program-alpha", "program-beta"]))


class PortGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.files = (os.path.join(self.tmp.name, "tcp"), os.path.join(self.tmp.name, "tcp6"))
        for path, text in zip(self.files, (TCP4, TCP6)):
            with open(path, "w") as handle:
                handle.write(text)
        for target, fake in (("pwd.getpwuid", fake_pw), ("grp.getgrnam", fake_gr)):
            patcher = mock.patch("cybertron.portguard." + target, side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_listener_uids(self):
        self.assertEqual(portguard.listener_uids(11434, self.files), {1000})
        self.assertEqual(portguard.listener_uids(22, self.files), {0})
        self.assertEqual(portguard.listener_uids(8080, self.files), {1001})
        self.assertEqual(portguard.listener_uids(9999, self.files), set())
        self.assertEqual(portguard.listener_uids(11434, ("/nonexistent",)), set())

    def test_loopback_port(self):
        for url, port in (("http://127.0.0.1:11434/v1", 11434), ("http://localhost:1234/v1", 1234),
                          ("http://[::1]:8080/v1", 8080), ("https://127.0.0.2/v1", 443), ("http://127.0.0.1/v1", 80),
                          ("http://x.localhost:5000", 5000)):
            self.assertEqual(portguard.loopback_port(url), port, url)
        for url in ("https://api.openai.com/v1", "http://192.168.1.5:11434/v1", "http://host.lima.internal:11434",
                    "http://127.0.0.1:99999/v1", "not a url"):
            self.assertIsNone(portguard.loopback_port(url), url)

    def test_other_names_for_this_machine(self):
        """0.0.0.0, ::, a trailing dot, short IPv4 forms, the VM's own address, its host name and
        /etc/hosts names all reach a listener on this machine: they are checked too."""
        hosts = os.path.join(self.tmp.name, "hosts")
        with open(hosts, "w") as handle:
            handle.write("127.0.1.1 grid-vm grid-vm.lan  # comment\n192.168.5.15 me.internal\n203.0.113.9 far.example\n")
        own = {"192.168.5.15", "fd00::15"}
        with mock.patch.object(portguard, "is_own_address", side_effect=lambda ip: str(ip) in own), \
                mock.patch.object(portguard.socket, "gethostname", return_value="lima-cybertron"):
            for url in ("http://0.0.0.0:11434/v1", "http://[::]:11434/v1", "http://localhost.:11434/v1",
                        "http://127.1:11434/v1", "http://2130706433:11434/v1", "http://0x7f.1:11434/v1",
                        "http://[::ffff:127.0.0.1]:11434/v1", "http://192.168.5.15:11434/v1",
                        "http://[fd00::15]:11434/v1", "http://LIMA-cybertron:11434/v1", "http://grid-vm.lan:11434/v1",
                        "http://me.internal.:11434/v1"):
                self.assertEqual(portguard.loopback_port(url, hosts), 11434, url)
            for url in ("http://192.168.5.2:11434/v1", "http://far.example:11434/v1", "http://1.2.3.4:11434/v1",
                        "http://api.example.com/v1", "http://[2001:db8::1]:11434/v1"):
                self.assertIsNone(portguard.loopback_port(url, hosts), url)
            error = portguard.squatter_error("http://0.0.0.0:11434/v1", self.files)
            self.assertIn("program-alpha", error)

    def test_own_address_probe(self):
        import ipaddress
        self.assertTrue(portguard.is_own_address(ipaddress.ip_address("127.0.0.1")))
        self.assertFalse(portguard.is_own_address(ipaddress.ip_address("192.0.2.1")))     # TEST-NET-1

    def test_program_uids(self):
        self.assertTrue(portguard.is_program_uid(1000))
        self.assertFalse(portguard.is_program_uid(0))
        self.assertFalse(portguard.is_program_uid(999))
        self.assertFalse(portguard.is_program_uid(1002))       # named like a program, not in the group
        self.assertFalse(portguard.is_program_uid(4242))

    def test_squatter_error(self):
        error = portguard.squatter_error("http://127.0.0.1:11434/v1", self.files)
        self.assertIn("program-alpha", error)
        self.assertIn("port 11434", error)
        self.assertIn("program-beta", portguard.squatter_error("http://[::1]:8080/v1", self.files))
        self.assertIsNone(portguard.squatter_error("http://127.0.0.1:22/v1", self.files))     # root's
        self.assertIsNone(portguard.squatter_error("http://127.0.0.1:9999/v1", self.files))   # nobody's
        self.assertIsNone(portguard.squatter_error("https://api.example.com/v1", self.files))

    def test_llm_client_refuses_before_connecting(self):
        row = {"id": 1, "name": "Local", "base_url": "http://127.0.0.1:11434/v1", "model": "qwen", "protocol": "openai"}
        client = llm.LLMClient(row, max_tries=1)
        with mock.patch.object(portguard, "squatter_error", return_value="held by program-alpha") as check, \
                mock.patch.object(client, "_open_session", side_effect=AssertionError("must not connect")):
            with self.assertRaises(llm.LLMError) as caught:
                asyncio.run(client.chat([{"role": "user", "content": "hi"}]))
            self.assertEqual(str(caught.exception), "held by program-alpha")
            self.assertEqual(asyncio.run(client.list_models()), [])
        self.assertTrue(check.call_args_list[0].args[0].startswith("http://127.0.0.1:11434/v1/"))


if __name__ == "__main__":
    unittest.main()
