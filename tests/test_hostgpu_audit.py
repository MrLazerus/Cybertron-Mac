"""The record of the GPU part: a chain, a witness in the system log, and the launcher's own lines."""
from __future__ import annotations

import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from cybertron_hostgpu import audit
from cybertron_hostgpu.audit import AuditLog


class TestAudit(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="ckg-"))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.witnessed: list[str] = []
        self.log = AuditLog(self.home, user="somebody", witness=self.witnessed.append)

    def fill(self, count: int = 5) -> None:
        for number in range(count):
            self.log.add("job.done", "Job %d is done." % number, job="job-%d" % number)

    def lines(self) -> list[bytes]:
        return self.log.path.read_bytes().splitlines(True)

    def test_a_chain(self):
        self.fill()
        self.assertEqual(self.log.verify(), {"ok": True, "entries": 5, "line": 0,
                                             "text": "The record is complete and unchanged."})
        self.assertEqual(self.log.path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(AuditLog(self.home, witness=self.witnessed.append).verify()["ok"])

    def test_every_change_is_found(self):
        self.fill()
        good = self.lines()
        cases = {"changed": (good[:2] + [good[2].replace(b"Job 2", b"Job 7")] + good[3:], 3),
                 "removed": (good[:1] + good[2:], 2), "swapped": ([good[1], good[0]] + good[2:], 1),
                 "first removed": (good[1:], 1), "not JSON": (good[:4] + [b"x\n"], 5)}
        for name, (lines, number) in cases.items():
            self.log.path.write_bytes(b"".join(lines))
            found = self.log.verify()
            self.assertEqual((found["ok"], found["line"]), (False, number), name)

    def test_the_system_log_finds_a_shorter_record(self):
        self.fill()
        self.log.add("off", "Turned off.", witness=True)
        self.assertEqual(len(self.witnessed), 1)
        other = "%s %s 9 %s" % (audit.TAG, "0" * 16, "1" * 64)      # another Cybertron home
        self.assertTrue(self.log.verify(self.witnessed + [other, "cybertron-gpu x", ""])["ok"])
        self.log.path.write_bytes(b"".join(self.lines()[:-2]))
        self.assertTrue(self.log.verify()["ok"])                    # the chain alone cannot tell
        self.assertFalse(self.log.verify(self.witnessed)["ok"])

    def test_every_50_entries_there_is_a_witness(self):
        self.fill(101)
        self.assertEqual([line.split()[2] for line in self.witnessed], ["50", "100"])

    def test_waiting_lines_of_the_launcher_come_in_order(self):
        self.fill(1)
        self.log.waiting.write_text('{"at": "2027-01-01T00:00:00Z", "event": "install", "text": "Started.", "who": "page"}\n'
                                    'rubbish\n{"at": "x", "event": "Bad Event", "text": ""}\n')
        self.log.add("on", "Turned on.")
        entries = self.log.entries()
        self.assertEqual([entry["event"] for entry in entries],
                         ["job.done", "install", "log.unreadable", "log.unreadable", "on"])
        self.assertEqual((entries[1]["noted_by"], entries[1]["at"], entries[1]["who"]),
                         ("launcher", "2027-01-01T00:00:00Z", "page"))
        self.assertFalse(self.log.waiting.exists())
        self.assertTrue(self.log.verify()["ok"])

    def test_a_line_cut_off_by_a_power_failure(self):
        self.fill(3)
        self.log.path.write_bytes(b"".join(self.lines())[:-20])
        self.log.add("on", "Turned on.")
        self.assertEqual([entry["event"] for entry in self.log.entries()], ["job.done", "job.done", "log.cut", "on"])
        self.assertTrue(self.log.verify()["ok"])

    def test_going_on_after_a_change_does_not_repair_it(self):
        self.fill(3)
        self.log.path.write_bytes(b"".join(self.lines()[:2]) + b"{}\n")
        self.log.add("on", "Turned on.")
        self.assertEqual(self.log.verify()["line"], 3)

    def test_two_writers(self):
        others = [threading.Thread(target=AuditLog(self.home, witness=self.witnessed.append).add, args=("on", "x"))
                  for _ in range(12)]
        for thread in others:
            thread.start()
        for thread in others:
            thread.join()
        self.assertEqual(self.log.verify()["entries"], 12)
        self.assertTrue(self.log.verify()["ok"])

    def test_texts_are_cleaned(self):
        self.log.add("error", "open /Users/somebody/x failed \x1b[1m", detail="/Users/somebody/y")
        text = self.log.path.read_text()
        self.assertNotIn("somebody", text)
        self.assertNotIn("\x1b", text)
        self.assertEqual(set(self.log.tail()[0]), {"at", "event", "text"})

    def test_the_system_log_never_stops_anything(self):
        with mock.patch.object(audit.subprocess, "run", side_effect=OSError("no")):
            audit.system_log("x")
            self.assertEqual(audit.system_log_lines(), [])

    def test_reading_the_system_log(self):
        out = json.dumps({"eventMessage": "cybertron-gpu a 1 b"}) + "\nrubbish\n" + json.dumps({"count": 1}) + "\n"
        with mock.patch.object(audit.sys, "platform", "darwin"), mock.patch.object(audit.subprocess, "run") as run:
            run.return_value.stdout = out.encode()
            self.assertEqual(audit.system_log_lines(), ["cybertron-gpu a 1 b", ""])


if __name__ == "__main__":
    unittest.main()
