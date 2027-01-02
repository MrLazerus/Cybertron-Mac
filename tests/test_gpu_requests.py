"""The one line the page can leave for the computer, and the documents that come back: gridctl, and how the server reads them."""

from __future__ import annotations

import io
import json
import os
import socket
import sys
import tarfile
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import gpu_support as G

from cybertron import gpu
from cybertron_common import hostgpu

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "hostgpu.json").read_text(encoding="utf-8"))
OFF = "off 0123456789abcdef"
TEST = "test 0123456789abcdef " + "0" * 32


class RequestTests(G.RootCase):
    def put(self, line, **kw):
        return self.ok("gpu-request", "put", stdin=(line + "\n").encode(), **kw)

    def wait(self):
        return self.ok("gpu-request", "wait", "1")["request"]

    @property
    def file(self):
        return self.root / "run/cybertron-hostgpu/request"

    def test_the_same_forms_on_both_sides(self):
        self.assertEqual(set(self.ctl.GPU_REQUESTS), set(hostgpu.REQUESTS))
        for line in FIXTURE["requests"]:
            hostgpu.parse_request(line)
            self.assertEqual(self.ctl.parse_gpu_request(line.encode()), line)
        for line in FIXTURE["not_requests"]:
            if isinstance(line, str):
                with self.assertRaises(hostgpu.HostGpuError):
                    hostgpu.parse_request(line)
                with self.assertRaises(self.ctl.UsageError, msg=line):      # gridctl gets it with the end of the line
                    self.ctl.parse_gpu_request(line.encode("utf-8", "replace") + b"\n")

    def test_put_and_take(self):
        self.put(TEST)
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.wait(), TEST)
        self.assertEqual((self.wait(), self.file.exists()), ("", False))

    def test_off_wins(self):
        self.put(TEST)
        self.assertIn("another request", self.refused("gpu-request", "put", stdin=TEST.encode()))
        self.put(OFF)
        self.assertIn("another request", self.refused("gpu-request", "put", stdin=TEST.encode()))
        self.put("off ffffffffffffffff")
        self.assertEqual(self.wait(), OFF)          # the first one stays

    def test_old_ones_are_forgotten(self):
        for line, expected in ((TEST, ""), (OFF, OFF)):
            self.put(line)
            os.utime(self.file, (time.time() - 121,) * 2)
            self.assertEqual(self.wait(), expected)
        self.put(TEST)
        os.utime(self.file, (time.time() - 121,) * 2)
        self.put(TEST)                              # an old one is not in the way
        self.file.write_text("rm -rf /\n")
        self.assertEqual(self.wait(), "")

    def test_what_is_not_a_request(self):
        for raw in (b"", b"on\n", b"x" * 300, OFF.encode() + b"\n\n", OFF.encode() + b" ; id", OFF.upper().encode()):
            self.assertTrue(self.refused("gpu-request", "put", stdin=raw))
        for args in ((), ("put", "x"), ("wait",), ("wait", "0"), ("wait", "51"), ("wait", "01"), ("take",)):
            self.assertTrue(self.refused("gpu-request", *args))

    def test_locked(self):
        self.ok("feature-lock", "gpu", "on")
        self.assertIn("locked", self.refused("gpu-request", "put", stdin=TEST.encode()))
        self.put(OFF)

    def test_documents(self):
        folder = self.root / "run/cybertron-hostgpu"
        raw = json.dumps(FIXTURE["offer"], indent=1).encode()
        self.ok("gpu-host-state", "offer", stdin=raw)
        self.assertEqual((folder / "offer.json").read_bytes(), raw)     # byte for byte, for the digest
        self.assertEqual((folder / "offer.json").stat().st_mode & 0o777, 0o640)
        for name, data in (("offer", b'{"a": "' + b"x" * 16384 + b'"}'), ("beside", b'{"a": "' + b"x" * 4096 + b'"}'), ("progress", b"[]"),
                           ("progress", b""), ("progress", b"\xff"), ("progress", b"[" * 4000), ("../x", b"{}"), ("key", b"{}")):
            self.assertTrue(self.refused("gpu-host-state", name, stdin=data), name)

    def test_the_files_of_an_upgrade(self):
        """What the launcher reads: two members with these names, the same bytes, and nothing else on standard output."""
        self.assertIn("no files", self.refused("gpu-host-bundle"))
        self.assertEqual(gpu.HOST_FILES.relative_to(gpu.paths.INSTALL_DIR), Path(self.ctl.GPU_BUNDLE).relative_to(self.ctl.INSTALL_DIR))
        files = {"host-bundle.tar": os.urandom(70_000), "host-bundle.tar.sig": b"signature\n"}
        folder = self.root / "opt/cybertron/hostgpu"
        folder.mkdir(parents=True)
        (folder / "host-bundle.tar").write_bytes(files["host-bundle.tar"])
        self.assertIn("no files", self.refused("gpu-host-bundle"))         # never without the signature
        (folder / "host-bundle.tar.sig").write_bytes(files["host-bundle.tar.sig"])
        out = io.BytesIO()
        with mock.patch.object(sys, "stdout", io.TextIOWrapper(out)) as text, mock.patch.dict(os.environ):
            self.assertEqual(self.ctl.main(["gridctl", "gpu-host-bundle"]), 0)
            text.detach()
        with tarfile.open(fileobj=io.BytesIO(out.getvalue()), mode="r:") as tar:
            self.assertEqual({member.name: tar.extractfile(member).read() for member in tar}, files)
        with mock.patch.object(self.ctl, "GPU_BUNDLE_BYTES", 1000):
            self.assertIn("too big", self.refused("gpu-host-bundle"))

    def test_who_may(self):
        names = {1001: "cybertron", 1002: "program-scout", 1003: "somebody"}
        with mock.patch.object(self.ctl.pwd, "getpwuid", lambda uid: types.SimpleNamespace(pw_name=names[uid])), \
                mock.patch.object(self.ctl, "user_in_program_group", lambda name: False):
            for uid in ("1001", "1002", "77", "x"):
                with mock.patch.dict(os.environ, SUDO_UID=uid):
                    for args in (("gpu-request", "wait", "1"), ("gpu-host-state", "offer"), ("gpu-link", "prepare", "somebody"), ("gpu-link", "on"),
                                 ("gpu-host-bundle",)):
                        self.assertIn("administers", self.refused(*args, stdin=b"ab" * 32), (uid, args))
                    self.put(OFF)
                    self.ok("gpu-link", "status")
                    self.ok("gpu-link", "off")
            with mock.patch.dict(os.environ, SUDO_UID="1003"):
                self.assertEqual(self.wait(), OFF)
                self.ok("gpu-link", "prepare", "somebody")
        for login in ("cybertron", "program-scout", "../x", "A", ""):
            self.assertTrue(self.refused("gpu-link", "prepare", login))


class ReadingTests(unittest.TestCase):
    """What the server makes of the folder. Whatever is in it, nothing may throw."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def test_an_empty_folder(self):
        self.assertEqual(gpu.read_folder(self.folder), gpu.Seen())
        self.assertEqual(gpu.read_folder(self.folder / "missing"), gpu.Seen())

    def test_good_documents(self):
        raw = json.dumps(FIXTURE["offer"]).encode()
        (self.folder / "offer.json").write_bytes(raw)
        (self.folder / "beside.json").write_text(json.dumps({"nonce": "0" * 32, "free_gb": 5, "memory_in_use_gb": 3, "helper": True}))
        (self.folder / "progress.json").write_text(json.dumps(FIXTURE["progress"]))
        (self.folder / "key").write_text("ab" * 32 + "\n")
        seen = gpu.read_folder(self.folder)
        self.assertEqual((seen.offer, seen.offer_digest), (FIXTURE["offer"], hostgpu.sha256(raw)))
        self.assertEqual(seen.beside, {"nonce": "0" * 32, "free_gb": 5, "memory_in_use_gb": 3, "ended": ""})
        for ended, wanted in (("owner", "owner"), ("failed", "failed"), ("", ""), ("else", ""), (["owner"], ""), (None, "")):
            (self.folder / "beside.json").write_text(json.dumps({**seen.beside, "ended": ended}))
            self.assertEqual(gpu.read_folder(self.folder).beside["ended"], wanted)
        self.assertEqual((seen.key, seen.progress["phase"]), (b"\xab" * 32, FIXTURE["progress"]["phase"]))

    def test_bad_ones(self):
        for name in ("offer.json", "beside.json", "progress.json", "key"):
            for raw in (b"", b"{}", b"null", b"\xff", b"[" * 4000, b"x" * 20000, b'{"nonce": "x", "free_gb": -1}'):
                (self.folder / name).write_bytes(raw)
                seen = gpu.read_folder(self.folder)
                self.assertEqual((seen.offer, seen.beside, seen.progress, seen.key), (None,) * 4, (name, raw[:20]))
            (self.folder / name).unlink()
            (self.folder / name).symlink_to("/etc/hosts")
            gpu.read_folder(self.folder)
            (self.folder / name).unlink()

    def test_whose_socket_it_is(self):
        link = self.folder / "link"
        link.mkdir(mode=0o710)
        self.folder.chmod(0o750)
        self.assertFalse(gpu.socket_in_order(self.folder))
        sock = socket.socket(socket.AF_UNIX)
        self.addCleanup(sock.close)
        sock.bind(str(link / "link.sock"))
        self.assertTrue(gpu.socket_in_order(self.folder))
        for path, mode, good in ((self.folder, 0o755, 0o750), (self.folder, 0o770, 0o750), (link, 0o730, 0o710), (link, 0o711, 0o710)):
            path.chmod(mode)
            self.assertFalse(gpu.socket_in_order(self.folder), (path, oct(mode)))
            path.chmod(good)
        (link / "link.sock").unlink()
        (link / "link.sock").symlink_to("/var/run/syslog")
        self.assertFalse(gpu.socket_in_order(self.folder))


if __name__ == "__main__":
    unittest.main()
