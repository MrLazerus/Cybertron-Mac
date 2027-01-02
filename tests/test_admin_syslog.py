"""Forwarding to a log collector (SPEC section 13.2), against a collector on this machine."""

from __future__ import annotations

import asyncio
import json
import re
import ssl
import unittest
from unittest import mock

from admin_tls_support import OPENSSL, Authority, Collector, until
from test_foundation_support import Harness

from cybertron.admin import syslog

LINE = re.compile(
    rb"<(\d{1,3})>1 (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z) (\S{1,255}) cybertron (\d+) (\S{1,32}) "
    rb'\[cybertron@32473((?: [a-z_]+="(?:[^"\\\]]|\\["\\\]])*")*)\] \xef\xbb\xbf(.*)', re.S)


def event(**over) -> dict:
    return {"uid": "u1", "at": "2027-01-01T10:00:00.000Z", "kind": "tool", "category": "runs", "status": "ok", "program": "scout", "run_id": 4,
            "title": "shell_exec: cat diary", "detail": {"name": "shell_exec", "args": {"command": "cat diary"}}, **over}


class FormatTests(unittest.TestCase):
    def test_the_line_is_rfc_5424(self):
        raw = syslog.message(event(), "grid", False)
        found = LINE.fullmatch(raw)
        self.assertIsNotNone(found, raw)
        self.assertEqual(int(found[1]), 16 * 8 + 6)
        self.assertEqual((found[3], found[5]), (b"grid", b"tool"))
        self.assertIn(b'run_id="4"', found[6])

    def test_severity_and_facility(self):
        self.assertEqual(syslog.message(event(category="security", status="denied"), "g", False)[:5], b"<84>1")      # 10*8+4
        self.assertEqual(syslog.message(event(category="admin", status="error"), "g", False)[:6], b"<107>1")         # 13*8+3

    def test_no_content_unless_wanted(self):
        self.assertNotIn(b"diary", syslog.message(event(), "g", False))
        self.assertIn(b"cat diary", syslog.message(event(), "g", True))

    def test_nobody_can_forge_a_line(self):
        nasty = 'x"] evil\n17 <13>1 - - - - - - gotcha\x1b[2J\\'
        for contents in (False, True):
            raw = syslog.message(event(program=nasty, title=nasty, actor=nasty, status=nasty), "h\nx y", contents)
            self.assertIsNotNone(LINE.fullmatch(raw), raw)
            self.assertNotIn(b"\n", raw)
            self.assertNotIn(b"\x1b", raw)

    def test_names_others_have_chosen_are_contents(self):
        for kind, name in (("change", "my secret plan"), ("tool", "diary_of_ann"), ("tool", "mcp__ann__read_diary")):
            raw = syslog.message(event(kind=kind, title="t", detail={"name": name, "action": "program.create", "what": "ann wrote this"}), "g", False)
            for word in (b"ann", b"plan", b"diary"):
                self.assertNotIn(word, raw)
            self.assertIn(name.encode(), syslog.message(event(kind=kind, detail={"name": name}), "g", True))
        self.assertIn(b'tool="shell_exec"', syslog.message(event(kind="tool", detail={"name": "shell_exec"}), "g", False))

    def test_a_long_value_cuts_only_itself(self):
        nasty = '"' * 9000
        raw = syslog.message(event(program=nasty, actor=nasty, kind="change", detail={"action": nasty}, title="x" * 9000), "g" * 300, True)
        self.assertIsNotNone(LINE.fullmatch(raw), raw[:300])
        self.assertLessEqual(len(raw), syslog.MAX_LINE)

    def test_length(self):
        raw = syslog.message(event(title="ä" * 20000), "g", True)
        self.assertLessEqual(len(raw), syslog.MAX_LINE)
        raw.decode("utf-8")
        self.assertEqual(syslog.frame(b"abc"), b"3 abc")


@unittest.skipUnless(OPENSSL, "needs the openssl command")
class ForwardTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.ca, cls.other = Authority(), Authority()
        cls.pair = cls.ca.issue("localhost", "DNS:localhost,IP:127.0.0.1")
        cls.client = cls.ca.issue("client")
        cls.stranger = cls.other.issue("stranger")
        cls.wrong_name = cls.ca.issue("elsewhere")

    @classmethod
    def tearDownClass(cls):
        cls.ca.close()
        cls.other.close()

    async def asyncSetUp(self):
        self.h = await Harness.start(auth_mode="none")
        self.addAsyncCleanup(self.h.close)
        self.fast()

    def fast(self):
        self.log = self.h.ctx.admin.syslog
        self.log.settle, self.log.retry, self.log._pause = 0.2, (0.05, 0.2), 0.05

    async def collector(self, *pair, **kw) -> Collector:
        found = await Collector(*(pair or self.pair), **kw).start()
        self.addAsyncCleanup(found.stop)
        return found

    def body(self, collector: Collector, **over) -> dict:
        return {"on": True, "host": "localhost", "port": collector.port, "ca": self.ca.pem, **over}

    def tick(self, n: int, category="user") -> None:
        self.h.ctx.audit.log("user", "provider.update", {"number": "n%d" % n})

    def numbers(self, collector: Collector) -> set[str]:
        return set(re.findall(r"n\d+", b"\n".join(collector.lines).decode()))

    async def save(self, body: dict, expect=200) -> dict:
        return await self.h.call("PUT", "/api/admin/syslog", body, expect=expect)

    async def test_off_by_default_and_checks_the_certificate(self):
        got = await self.h.call("GET", "/api/admin/syslog")
        self.assertEqual((got["on"], got["verify"], got["contents"], got["port"]), (False, True, False, 6514))
        self.tick(1)
        self.assertEqual(self.log.queued()[0], 0)

    async def test_events_arrive_over_tls_1_3(self):
        col = await self.collector()
        await self.save(self.body(col))
        self.tick(1)
        await until(lambda: any(b"provider.update" in line for line in col.lines))
        self.assertEqual(set(col.versions), {"TLSv1.3"})
        self.assertEqual(col.bad, [])
        for line in col.lines:
            self.assertIsNotNone(LINE.fullmatch(line), line)
        self.assertFalse(any(b"n1" in line for line in col.lines))        # contents are off
        await until(lambda: self.log.queued()[0] == 0)

    async def test_tls_1_2_still_works(self):
        col = await self.collector(newest=ssl.TLSVersion.TLSv1_2)
        await self.save(self.body(col))
        await until(lambda: col.lines)
        self.assertEqual(set(col.versions), {"TLSv1.2"})

    async def test_an_unknown_certificate_gets_nothing(self):
        col = await self.collector()
        await self.save(self.body(col, ca=self.other.pem))
        await until(lambda: self.log.status()["error"])
        self.assertIn("not trusted", self.log.status()["error"])
        self.assertEqual(col.lines, [])
        self.assertGreater(self.log.queued()[0], 0)

    async def test_a_certificate_for_another_name(self):
        col = await self.collector(*self.wrong_name)
        answer = await self.h.call("POST", "/api/admin/syslog/test", self.body(col))
        self.assertFalse(answer["ok"])
        self.assertIn("another name", answer["text"])
        self.assertEqual(col.lines, [])

    async def test_mutual_tls(self):
        col = await self.collector(client_ca=self.ca.folder / "ca.pem")
        answer = await self.h.call("POST", "/api/admin/syslog/test", self.body(col))
        self.assertFalse(answer["ok"])
        self.assertIn("client certificate", answer["text"])
        cert, key = (p.read_text() for p in self.client)
        answer = await self.h.call("POST", "/api/admin/syslog/test", self.body(col, cert=cert, key=key))
        self.assertTrue(answer["ok"], answer)
        await until(lambda: any(b"Test event from Cybertron" in line for line in col.lines))
        bad_cert, bad_key = (p.read_text() for p in self.stranger)
        self.assertFalse((await self.h.call("POST", "/api/admin/syslog/test", self.body(col, cert=bad_cert, key=bad_key)))["ok"])
        got = await self.save(self.body(col, cert=cert, key=key))
        self.assertTrue(got["has_key"])
        self.assertNotIn("key", got)
        self.assertNotIn(key.splitlines()[3], json.dumps(await self.h.call("GET", "/api/admin/syslog")))
        self.assertNotIn(key.splitlines()[3], self.h.ctx.admin.redactor.text("x " + key.splitlines()[3]))
        before = len(col.lines)
        self.tick(1)
        await until(lambda: len(col.lines) > before)
        await self.save({"key": "", "cert": ""})
        self.assertFalse((await self.h.call("GET", "/api/admin/syslog"))["has_key"])

    async def test_a_pair_that_does_not_fit(self):
        body = {"host": "localhost", "cert": self.client[0].read_text(), "key": self.stranger[1].read_text()}
        await self.save(body, expect=400)
        await self.save({"host": "localhost", "cert": self.client[0].read_text()}, expect=400)
        await self.save({"host": "localhost", "ca": "no certificate"}, expect=400)

    async def test_nothing_is_lost_while_the_collector_is_away(self):
        col = await self.collector()
        await self.save(self.body(col, contents=True))
        self.tick(1)
        await until(lambda: "n1" in self.numbers(col))
        await col.stop()
        for n in range(2, 40):
            self.tick(n)
        await until(lambda: self.log.status()["error"])
        await col.start(col.port)
        await until(lambda: {"n%d" % n for n in range(1, 40)} <= self.numbers(col))
        await until(lambda: self.log.queued()[0] == 0)

    async def test_the_queue_outlives_a_restart(self):
        col = await self.collector()
        port = col.port
        await col.stop()
        await self.save(self.body(col, contents=True))
        self.tick(7)
        data = self.h.data
        kept = self.log.queued()[0]
        self.assertGreater(kept, 0)
        from cybertron.db import Database
        again = Database(data / "grid.db")
        self.addCleanup(again.close)
        self.assertEqual(again.one("SELECT COUNT(*) AS n FROM admin_syslog_queue")["n"], kept)
        await col.start(port)
        await until(lambda: "n7" in self.numbers(col))

    async def test_contents_are_taken_back_from_what_waits(self):
        col = await self.collector()
        port = col.port
        await col.stop()
        for change in ({"contents": False}, {"host": "127.0.0.1"}, {"port": 7}, {"verify": False}):
            await self.save(self.body(col, contents=True))
            self.tick(5)
            self.assertIsNotNone(self.h.ctx.db.one("SELECT 1 AS x FROM admin_syslog_queue WHERE instr(more, 'n5')"))
            await self.save(change)
            self.assertIsNone(self.h.ctx.db.one("SELECT 1 AS x FROM admin_syslog_queue WHERE instr(more, 'n5') OR instr(line, 'n5')"))
            row = self.h.ctx.db.one("SELECT COUNT(*) AS n, SUM(size) AS size FROM admin_syslog_queue")
            self.assertEqual(self.log.queued(), (row["n"], row["size"]))
        await self.save({"contents": False})
        await col.start(port)
        await until(lambda: self.log.queued()[0] == 0)
        self.assertNotIn("n5", self.numbers(col))

    async def test_a_line_that_was_not_confirmed_stays(self):
        col = await self.collector()
        with mock.patch.object(syslog, "unconfirmed", lambda writer: 1 << 30):
            await self.save(self.body(col, contents=True))
            self.tick(1)
            await until(lambda: "n1" in self.numbers(col))
            await asyncio.sleep(0.6)
            self.assertGreater(self.log.queued()[0], 0)
            with mock.patch.object(syslog, "STUCK", 0.1):
                await until(lambda: self.log.status()["error"])
        await until(lambda: self.log.queued()[0] == 0)

    async def test_what_the_other_side_does_not_read_counts_as_unconfirmed(self):
        release = asyncio.Event()

        async def deaf(reader, writer):
            writer.transport.pause_reading()
            await release.wait()
            writer.close()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(*self.pair)
        server = await asyncio.start_server(deaf, "127.0.0.1", 0, ssl=context)
        self.addCleanup(server.close)
        self.addCleanup(release.set)
        _, writer = await self.log._connect({**syslog.DEFAULTS, "host": "localhost", "port": server.sockets[0].getsockname()[1], "ca": self.ca.pem})
        self.addCleanup(writer.close)
        await asyncio.sleep(0.1)
        self.assertEqual(syslog.unconfirmed(writer), 0)
        writer.write(b"x" * 30_000_000)
        await asyncio.sleep(0.2)
        self.assertGreater(syslog.unconfirmed(writer), 1_000_000)
        release.set()

    async def test_a_full_queue_drops_the_oldest_and_says_so(self):
        col = await self.collector()
        port = col.port
        await col.stop()
        await self.save(self.body(col, contents=True, max_mb=1))
        self.log.config()["max_mb"] = 0.1          # smaller than the page allows, to fill it quickly
        big = "x" * 5000
        for n in range(400):
            self.h.ctx.audit.log("user", "provider.update", {"number": "n%d" % n, "big": big + str(n)})
        self.assertLessEqual(self.log.queued()[1], 0.1 * 1024 * 1024)
        self.assertGreater(self.log._dropped, 0)
        self.assertEqual(len(self.h.ctx.audit.entries(action="syslog.queue_full")), 1)
        await col.start(port)
        await until(lambda: any(b"events were dropped" in line for line in col.lines))
        await until(lambda: "n399" in self.numbers(col))
        self.assertNotIn("n0", self.numbers(col))

    async def test_only_the_chosen_kinds(self):
        col = await self.collector()
        await self.save(self.body(col, categories=["security"]))
        self.tick(1)
        self.h.ctx.audit.log("user", "grid.kill_on")
        await until(lambda: any(b"grid.kill_on" in line for line in col.lines))
        self.assertFalse(any(b"provider.update" in line for line in col.lines))
        self.assertTrue(all(b'category="security"' in line for line in col.lines))

    async def test_it_works_while_recording_is_off(self):
        col = await self.collector()
        await self.h.call("PUT", "/api/admin/recorder/settings", {"on": False})
        await self.save(self.body(col))
        self.tick(1)
        await until(lambda: any(b"provider.update" in line for line in col.lines))

    async def test_without_the_check_it_says_so(self):
        col = await self.collector(*self.stranger)
        answer = await self.h.call("POST", "/api/admin/syslog/test", self.body(col, verify=False, ca=""))
        self.assertTrue(answer["ok"])
        self.assertIn("nobody checked", answer["text"])

    async def test_plain_words_when_nothing_answers(self):
        col = await self.collector()
        await col.stop()
        answer = await self.h.call("POST", "/api/admin/syslog/test", self.body(col))
        self.assertIn("Nothing answers", answer["text"])
        self.assertIn("was not found", (await self.h.call("POST", "/api/admin/syslog/test", self.body(col, host="no-such-name.invalid")))["text"])

    async def test_bad_settings(self):
        for body in ({"on": True}, {"host": "a b"}, {"host": "-x"}, {"host": "https://x"}, {"port": 0}, {"categories": ["all"]}, {"max_mb": 0}):
            await self.save(body, expect=400)

    async def test_off_sends_nothing_more_and_clear_empties(self):
        col = await self.collector()
        await col.stop()
        await self.save(self.body(col))
        self.tick(1)
        await self.save({"on": False})
        count = self.log.queued()[0]
        self.assertGreater(count, 0)
        self.tick(2)
        self.assertEqual(self.log.queued()[0], count)
        await self.h.call("POST", "/api/admin/syslog/clear", {})
        self.assertEqual(self.log.queued()[0], 0)
