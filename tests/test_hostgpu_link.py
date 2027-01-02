"""The link of the GPU service: the hello, signatures, counters, and who is let in."""
from __future__ import annotations

import json
import secrets
import socket
import time
import unittest

from cybertron_common import hostgpu
from cybertron_hostgpu import link
from cybertron_hostgpu.link import Wire
from hostgpu_support import LinkClient, Rig

GONE = (OSError, EOFError, ValueError)


class TestLink(unittest.TestCase):
    def setUp(self):
        self.rig = Rig(self)
        self.client = self.rig.connect()
        self.path = self.rig.service.link.path

    def raw(self) -> Wire:
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(conn.close)
        conn.settimeout(10)
        conn.connect(str(self.path))
        return Wire(conn)

    def ended(self, wire: Wire) -> bool:
        try:
            wire.line(70_000, 8)
        except (EOFError, ConnectionError):
            return True
        return False

    def test_only_this_account_can_open_it(self):
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)

    def test_another_account_gets_not_even_a_hello(self):
        self.rig.service.link._uid = 12345
        wire = self.raw()
        self.assertTrue(self.ended(wire))
        end = time.monotonic() + 5
        while "link.refused" not in self.rig.events() and time.monotonic() < end:
            time.sleep(0.01)
        self.assertIn("link.refused", self.rig.events())

    def test_a_wrong_key_learns_nothing(self):
        wire = self.raw()
        hello = json.loads(wire.line(1024, 5))
        self.assertEqual(set(hello), {"hello", "version", "nonce"})
        nonce = secrets.token_hex(32)
        wire.send(json.dumps({"nonce": nonce, "mac": hostgpu.hello_mac(b"x" * 32, "server", hello["nonce"], nonce)}).encode()
                  + b"\n")
        self.assertTrue(self.ended(wire))
        self.assertTrue(self.client.ask("state")["ok"])             # the real one is not disturbed

    def test_our_own_signature_is_not_an_answer(self):
        """What the host signs in its hello cannot be sent back to it as the server's."""
        wire = self.raw()
        hello = json.loads(wire.line(1024, 5))
        wire.send(json.dumps({"nonce": hello["nonce"], "mac": hostgpu.hello_mac(
            self.rig.key, "server", hello["nonce"], hello["nonce"])}).encode() + b"\n")
        self.assertTrue(self.ended(wire))

    def test_a_new_hello_ends_the_older_connection(self):
        newer = self.rig.again()
        self.assertTrue(newer.ask("state")["ok"])
        with self.assertRaises(GONE):
            self.client.ask("state")

    def test_a_recorded_connection_cannot_be_played_again(self):
        sent = []
        keep = self.client.wire.send
        self.client.wire.send = lambda data: (sent.append(data), keep(data))
        self.client.ask("pause")
        self.client.ask("resume")
        recorded = sent[0]
        keep(recorded)                                              # the same message on the same connection
        self.assertTrue(self.ended(self.client.wire))
        newer = self.rig.again()
        newer.wire.send(recorded)                                   # and on a new one
        self.assertTrue(self.ended(newer.wire))
        self.assertEqual(self.rig.service.state, "on")

    def test_a_changed_message_ends_the_connection(self):
        line = self.client.seal.seal({"verb": "state"})
        self.client.wire.send(line.replace(b'"state"', b'"pause"'))
        self.assertTrue(self.ended(self.client.wire))
        self.assertEqual(self.rig.service.state, "on")

    def test_rubbish_and_endless_lines(self):
        for data in (b"\n", b"[]\n", b"x" * 70_000, b'{"n": 0}\n'):
            client = self.rig.again()
            try:
                client.wire.send(data)
                self.assertTrue(self.ended(client.wire))
            except ConnectionError:
                pass

    def test_unknown_words_are_answered_and_written_down(self):
        answer = self.client.ask("explode")
        self.assertEqual((answer["ok"], answer["code"]), (False, "unknown"))
        self.assertEqual(self.client.ask("state", b"body")["code"], "unknown")
        self.assertTrue(self.client.ask("state")["ok"])             # the connection goes on
        self.assertIn("link.refused", self.rig.events())

    def test_failures_slow_down(self):
        for _ in range(6):
            wire = self.raw()
            wire.line(1024, 10)
            wire.send(b"{}\n")
            self.assertTrue(self.ended(wire))
        end = time.monotonic() + 3
        while self.rig.service.link._failures < 6 and time.monotonic() < end:
            time.sleep(0.01)
        began = time.monotonic()
        self.raw().line(1024, 10)
        self.assertGreater(time.monotonic() - began, 1)
        self.rig.again()                                            # the right key starts it anew
        self.assertEqual(self.rig.service.link._failures, 0)

    def test_the_key_dies_with_off(self):
        self.rig.service.off("sudo")
        with self.assertRaises(GONE):
            LinkClient(self.path, self.rig.key, 2)
        self.assertFalse(self.path.exists())

    def test_peer_uid(self):
        one, two = socket.socketpair(socket.AF_UNIX)
        self.addCleanup(one.close)
        self.addCleanup(two.close)
        import os
        self.assertEqual(link.peer_uid(one), os.getuid())


if __name__ == "__main__":
    unittest.main()
