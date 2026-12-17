"""GET /api/host and server/cybertron/hostinfo.py: memory, CPU load and disk of the grid machine.

Pure parsing and thresholds with fixtures; the snapshot with fake sources (including none at
all, as on the macOS dev fake); the cache; and the route behind the same checks as every
other /api route, with and without a login.
"""

from __future__ import annotations

import os
import unittest
from types import SimpleNamespace

from test_foundation_support import H, Harness

from cybertron import hostinfo  # noqa: E402

MEMINFO = """\
MemTotal:        6050052 kB
MemFree:         4100000 kB
MemAvailable:    5613568 kB
Buffers:           40000 kB
Cached:          1200000 kB
SwapCached:            0 kB
SwapTotal:       2097148 kB
SwapFree:        1048574 kB
HugePages_Total:       0
Hugepagesize:       2048 kB
garbage line without a number
"""


def vfs(total_gb, free_gb, frsize=4096):
    return SimpleNamespace(f_blocks=int(total_gb * 1e9 / frsize), f_bavail=int(free_gb * 1e9 / frsize),
                           f_frsize=frsize)


def fake_sources(meminfo=MEMINFO, osrelease="6.8.0-90-generic\n", lima=False, statvfs=None, devs=None,
                 load=(0.42, 0.31, 0.2), cpus=6):
    files = {hostinfo.MEMINFO: meminfo, hostinfo.OSRELEASE: osrelease}
    devs = devs or {"/": 1}

    def read(path):
        return files.get(path)

    def stat(path):
        if path not in devs:
            raise OSError(2, "missing")
        return SimpleNamespace(st_dev=devs[path])

    def loadavg():
        if load is None:
            raise OSError("no loadavg")
        return load

    def sv(path):
        table = statvfs if statvfs is not None else {"/": vfs(12.6, 10.8)}
        if path not in table:
            raise OSError(2, "missing")
        return table[path]

    return dict(read=read, statvfs=sv, stat=stat, loadavg=loadavg, cpu_count=lambda: cpus,
                ismount=lambda p: lima and p == hostinfo.LIMA_CIDATA)


class ParseTests(unittest.TestCase):
    def test_parse_meminfo(self):
        info = hostinfo.parse_meminfo(MEMINFO)
        self.assertEqual(info["MemTotal"], 6050052)
        self.assertEqual(info["MemAvailable"], 5613568)
        self.assertEqual(info["HugePages_Total"], 0)
        self.assertNotIn("garbage", " ".join(info))
        self.assertEqual(hostinfo.parse_meminfo(""), {})
        self.assertEqual(hostinfo.parse_meminfo(None), {})

    def test_memory_block(self):
        memory, swap = hostinfo.memory_block(hostinfo.parse_meminfo(MEMINFO))
        self.assertEqual(memory, {"total_mb": 5908, "available_mb": 5482, "used_pct": 7})
        self.assertEqual(swap, {"total_mb": 2047, "used_mb": 1023})

    def test_old_kernel_without_memavailable(self):
        memory, _ = hostinfo.memory_block({"MemTotal": 4096000, "MemFree": 1024000, "Buffers": 0, "Cached": 1024000})
        self.assertEqual(memory["available_mb"], 2000)

    def test_missing_meminfo_is_null(self):
        memory, swap = hostinfo.memory_block({})
        self.assertEqual(memory, {"total_mb": None, "available_mb": None, "used_pct": None})
        self.assertEqual(swap, {"total_mb": None, "used_mb": None})

    def test_platform(self):
        self.assertEqual(hostinfo.detect_platform(lambda p: "5.15.167.4-microsoft-standard-WSL2", lambda p: True), "wsl")
        self.assertEqual(hostinfo.detect_platform(lambda p: "6.8.0-90-generic", lambda p: p == "/mnt/lima-cidata"), "lima")
        self.assertEqual(hostinfo.detect_platform(lambda p: "6.8.0-90-generic", lambda p: False), "linux")
        self.assertEqual(hostinfo.detect_platform(lambda p: None, lambda p: False), "linux")

        def broken(path):
            raise OSError("denied")
        self.assertEqual(hostinfo.detect_platform(lambda p: None, broken), "linux")


class PressureTests(unittest.TestCase):
    def mem(self, total, avail):
        return {"total_mb": total, "available_mb": avail}

    def test_memory_thresholds(self):
        p = hostinfo.pressure
        self.assertFalse(p(self.mem(16000, 4000), [], None, None)["memory"])
        self.assertTrue(p(self.mem(16000, 2000), [], None, None)["memory"])        # under 15 %
        self.assertTrue(p(self.mem(4000, 700), [], None, None)["memory"])          # under 768 MB
        self.assertFalse(p(self.mem(4000, 800), [], None, None)["memory"])
        self.assertFalse(p(self.mem(None, None), [], None, None)["memory"])

    def test_disk_thresholds(self):
        p = hostinfo.pressure
        disk = lambda total, free: [{"label": "system", "total_gb": total, "free_gb": free}]
        self.assertFalse(p({}, disk(40, 20), None, None)["disk"])
        self.assertTrue(p({}, disk(100, 9), None, None)["disk"])                   # under 10 %
        self.assertTrue(p({}, disk(20, 2.9), None, None)["disk"])                  # under 3 GB
        self.assertFalse(p({}, disk(20, 3.1), None, None)["disk"])
        both = disk(40, 20) + [{"label": "data", "total_gb": 100, "free_gb": 1}]
        self.assertTrue(p({}, both, None, None)["disk"])

    def test_cpu_uses_the_five_minute_load(self):
        p = hostinfo.pressure
        self.assertTrue(p({}, [], [1, 9.1, 1], 6)["cpu"])
        self.assertFalse(p({}, [], [20, 8.9, 1], 6)["cpu"])        # a short burst is not pressure
        self.assertFalse(p({}, [], None, 6)["cpu"])
        self.assertFalse(p({}, [], [9, 9, 9], None)["cpu"])


class SnapshotTests(unittest.TestCase):
    def test_full_snapshot(self):
        snap = hostinfo.snapshot("/data", programs_running=3, **fake_sources(lima=True))
        self.assertEqual(set(snap), {"platform", "cpus", "load", "memory", "swap", "disks", "programs_running", "pressure"})
        self.assertEqual(snap["platform"], "lima")
        self.assertEqual(snap["cpus"], 6)
        self.assertEqual(snap["load"], [0.42, 0.31, 0.2])
        self.assertEqual(snap["memory"]["used_pct"], 7)
        self.assertEqual(snap["disks"], [{"label": "system", "total_gb": 12.6, "free_gb": 10.8, "used_pct": 14}])
        self.assertEqual(snap["programs_running"], 3)
        self.assertEqual(snap["pressure"], {"memory": False, "disk": False, "cpu": False})

    def test_data_disk_only_when_it_is_another_device(self):
        same = hostinfo.snapshot("/data", **fake_sources(devs={"/": 1, "/data": 1}))
        self.assertEqual([d["label"] for d in same["disks"]], ["system"])
        other = hostinfo.snapshot("/data", **fake_sources(devs={"/": 1, "/data": 2},
                                                          statvfs={"/": vfs(20, 10), "/data": vfs(200, 5)}))
        self.assertEqual([d["label"] for d in other["disks"]], ["system", "data"])
        self.assertTrue(other["pressure"]["disk"])

    def test_nothing_available_gives_nulls_not_errors(self):
        snap = hostinfo.snapshot("/nowhere", **fake_sources(meminfo=None, osrelease=None, statvfs={}, devs={},
                                                            load=None, cpus=None))
        self.assertEqual(snap["platform"], "linux")
        self.assertIsNone(snap["cpus"])
        self.assertIsNone(snap["load"])
        self.assertIsNone(snap["memory"]["total_mb"])
        self.assertEqual(snap["disks"], [])
        self.assertEqual(snap["pressure"], {"memory": False, "disk": False, "cpu": False})

    def test_real_machine_does_not_raise(self):
        snap = hostinfo.snapshot(os.getcwd())
        self.assertIn(snap["platform"], ("linux", "wsl", "lima"))
        self.assertTrue(snap["disks"])

    def test_no_paths_or_names_in_the_answer(self):
        text = repr(hostinfo.snapshot("/srv/secret-place", **fake_sources(devs={"/": 1, "/srv/secret-place": 2},
                                                                          statvfs={"/": vfs(20, 10), "/srv/secret-place": vfs(20, 10)})))
        self.assertNotIn("secret", text)
        self.assertNotIn("/", text.replace("used_pct", ""))


class CacheTests(unittest.TestCase):
    def test_reads_at_most_once_per_ttl(self):
        now = [100.0]
        reads = []

        def reader(data_dir):
            reads.append(data_dir)
            return {"cpus": len(reads), "programs_running": None}

        info = hostinfo.HostInfo("/d", ttl=5, clock=lambda: now[0], reader=reader)
        self.assertEqual(info.get(programs_running=2), {"cpus": 1, "programs_running": 2})
        now[0] += 4.9
        self.assertEqual(info.get(programs_running=5)["cpus"], 1)
        self.assertEqual(info.get(programs_running=5)["programs_running"], 5)       # always current
        now[0] += 0.2
        self.assertEqual(info.get()["cpus"], 2)
        self.assertEqual(reads, ["/d", "/d"])


class RouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_password_mode_needs_a_login(self):
        h = await Harness.start(auth_mode="password", login=False)
        try:
            resp = await h.client.get("/api/host")
            self.assertEqual(resp.status, 401)
            await h.setup_and_login()
            body = await h.call("GET", "/api/host")
            self.assertIn("pressure", body)
            self.assertEqual(body["programs_running"], 0)
            # GET only
            resp = await h.client.post("/api/host", headers=H, json={})
            self.assertEqual(resp.status, 405)
        finally:
            await h.close()

    async def test_no_login_mode_keeps_the_origin_and_host_checks(self):
        h = await Harness.start(auth_mode="none")
        try:
            body = await h.call("GET", "/api/host")
            self.assertEqual(set(body), {"platform", "cpus", "load", "memory", "swap", "disks", "programs_running", "pressure"})
            resp = await h.client.get("/api/host", headers={"Origin": "https://evil.example"})
            self.assertEqual(resp.status, 403)
            resp = await h.client.get("/api/host", headers={"Host": "evil.example"})
            self.assertIn(resp.status, (400, 403, 421))
        finally:
            await h.close()

    async def test_counts_running_desktops(self):
        h = await Harness.start(auth_mode="none")
        try:
            h.ctx.hostinfo = hostinfo.HostInfo(h.ctx.data_dir, reader=lambda d: {"cpus": 1})
            body = await h.call("GET", "/api/host")
            self.assertEqual(body, {"cpus": 1, "programs_running": 0})
        finally:
            await h.close()

    def test_programs_running_counts_only_running_desktops(self):
        from cybertron import api_core
        states = {"a": "running", "b": "stopped", "c": "running", "d": "starting"}
        ctx = SimpleNamespace(db=SimpleNamespace(q=lambda sql, params=(): [{"slug": s} for s in states]),
                              programs=SimpleNamespace(desktop_cached=lambda slug: states[slug]))
        self.assertEqual(api_core.programs_running(ctx), 2)


if __name__ == "__main__":
    unittest.main()
