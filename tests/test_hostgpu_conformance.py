"""The 13 points with the fake backend: that proves the cases and the shared core, and says nothing about a GPU."""
from __future__ import annotations

import unittest

from cybertron_hostgpu.conformance import CASES, Suite
from hostgpu_support import FakeBackend, Rig


class TestConformance(unittest.TestCase):
    def rows(self, **settings) -> dict:
        rig = Rig(self)
        for key, value in settings.items():
            setattr(rig.backend, key, value)
        self.assertTrue(rig.service.ready(lambda *_: None)["passed"])
        return {row["name"]: (row["result"], row["detail"]) for row in Suite(rig.service, 20).run()}

    def test_all_points(self):
        rows = self.rows()
        self.assertEqual(len(rows), 13)
        self.assertEqual({name: found for name, found in rows.items() if found[0] != "ok"}, {})

    def test_a_point_without_a_job_is_not_a_pass(self):
        rows = self.rows(conformance_job=lambda kind, owner: None, conformance_sandbox=lambda: None)
        self.assertEqual(rows["A job above the memory limit is stopped"][0], "not checked")
        self.assertEqual(rows["No network, and the self-test notices an open profile"][0], "not checked")

    def test_the_cases_notice_a_bad_backend(self):
        found = self.rows(conformance_sandbox=lambda: False, check=lambda job: None)
        self.assertEqual(found["No network, and the self-test notices an open profile"][0], "FAILED")
        self.assertEqual(found["Model files with code in them are refused"][0], "FAILED")

    def test_names(self):
        self.assertEqual(len({name for name, _ in CASES}), 13)
        self.assertEqual(FakeBackend.name, "mac-mlx")


if __name__ == "__main__":
    unittest.main()
