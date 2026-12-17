"""Zip brain import, the archive shelf, and the first-start / on-demand brain structure review."""

from __future__ import annotations

import asyncio
import inspect
import io
import json
import os
import sqlite3
import stat
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_foundation_support import H, FakeRuntime, Harness  # noqa: E402

import aiohttp  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from cybertron import brain_import, brain_review  # noqa: E402
from cybertron.app import create_app  # noqa: E402
from cybertron.brain import BUDGET_CHARS, MAX_FILE_CHARS, BrainStore, valid_name  # noqa: E402
from cybertron.db import Database  # noqa: E402
from cybertron.runtime import Runtime  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def make_zip(entries, *, compression=zipfile.ZIP_DEFLATED) -> bytes:
    """entries: iterable of (name, data) or zipfile.ZipInfo/data pairs."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


def symlink_info(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name)
    info.create_system = 3
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    return info


def patch_central(data: bytes, index: int, offset: int, fmt: str, value: int) -> bytes:
    """Overwrite one field of the index-th central directory record."""
    at = -1
    for _ in range(index + 1):
        at = data.index(b"PK\x01\x02", at + 1)
    out = bytearray(data)
    struct.pack_into(fmt, out, at + offset, value)
    return bytes(out)


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ctt-zip-"))
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        self.data = self.tmp / "data"
        self.db = Database(self.data / "grid.db")
        self.addCleanup(self.db.close)
        self.store = BrainStore(self.db, self.data)
        self.program = self.db.x("INSERT INTO programs(slug, name, display) VALUES('scout', 'Scout', 10)")
        self.store.seed_program(self.program, "Scout", "Tester")

    def run_import(self, data: bytes, program_id=None, name="pack.zip") -> dict:
        path = self.tmp / "upload.bin"
        path.write_bytes(data)
        return brain_import.import_zip(self.store, self.program if program_id is None else program_id, path, name)

    def names(self, program_id=None):
        return [f["name"] for f in self.store.list(self.program if program_id is None else program_id)]

    def tree(self):
        return sorted(str(p.relative_to(self.tmp)) for p in self.tmp.rglob("*") if p.is_file())


class ImportTests(StoreCase):
    def test_text_entries_become_reference_files_named_from_their_path(self):
        result = self.run_import(make_zip([
            ("export/README.md", "# Readme\n"),
            ("export/guides/deploy/rollback.markdown", "# Rollback\n"),
            ("export/notes.txt", b"\xef\xbb\xbfplain notes"),
            ("export/old.mdown", "old"),
            ("export/logo.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 20),
            ("export/guides/", ""),
        ]))
        self.assertEqual(result["archive"], "pack.zip")
        self.assertEqual([(i["name"], i["source"]) for i in result["imported"]], [
            ("README.md", "export/README.md"),
            ("guides - deploy - rollback.md", "export/guides/deploy/rollback.markdown"),
            ("notes.md", "export/notes.txt"),
            ("old.md", "export/old.mdown"),
        ])
        self.assertEqual(result["skipped"], [{"source": "export/logo.png", "reason": "not a markdown or text file"}])
        self.assertEqual(self.store.read(self.program, "notes.md"), "plain notes")           # BOM removed
        self.assertEqual(result["imported"][2]["chars"], len("plain notes"))
        for item in result["imported"]:
            info = self.store.info(self.program, item["name"])
            self.assertEqual((info["mode"], info["enabled"]), ("reference", True))
            self.assertTrue(valid_name(item["name"]))

    def test_no_common_folder_keeps_every_folder_in_the_name(self):
        result = self.run_import(make_zip([("a/x.md", "1"), ("b/x.md", "2"), ("x.md", "3")]))
        self.assertEqual([i["name"] for i in result["imported"]], ["a - x.md", "b - x.md", "x.md"])

    def test_zip_slip_absolute_and_backslash_paths_write_nothing(self):
        before = self.tree()
        result = self.run_import(make_zip([
            ("../escape.md", "x"), ("a/../../escape2.md", "x"), ("/etc/evil.md", "x"),
            ("C:/Windows/evil.md", "x"), ("..\\..\\evil.md", "x"), ("dir\\..\\..\\evil2.md", "x"),
            ("\\\\server\\share\\evil3.md", "x"), ("C:\\Windows\\evil4.md", "x"),
            ("ok.md", "fine"),
        ]))
        self.assertEqual([i["name"] for i in result["imported"]], ["ok.md"])
        reasons = {s["source"]: s["reason"] for s in result["skipped"]}
        self.assertEqual(reasons["../escape.md"], "unsafe path")
        self.assertEqual(reasons["a/../../escape2.md"], "unsafe path")
        self.assertEqual(reasons["/etc/evil.md"], "absolute path")
        self.assertEqual(reasons["C:/Windows/evil.md"], "absolute path")
        self.assertEqual(reasons["..\\..\\evil.md"], "unsafe path")
        self.assertEqual(reasons["dir\\..\\..\\evil2.md"], "unsafe path")
        self.assertEqual(reasons["\\\\server\\share\\evil3.md"], "absolute path")
        self.assertEqual(reasons["C:\\Windows\\evil4.md"], "absolute path")
        after = self.tree()
        self.assertEqual(sorted(set(after) - set(before)), ["data/programs/scout/brain/ok.md", "upload.bin"])
        self.assertFalse(any("escape" in p or "evil" in p for p in after))

    def test_windows_backslash_folders_are_folders(self):
        # PowerShell's Compress-Archive writes "Add-ons\\asset\\features.md".
        before = self.tree()
        result = self.run_import(make_zip([
            ("Add-ons\\asset\\features.md", "1"), ("Add-ons\\asset\\models\\bom.md", "2"),
            ("Core\\index.md", "3"), ("Core\\empty\\", ""), ("Core\\.git\\config.md", "x"),
            ("__MACOSX\\junk.md", "x"),
        ]))
        self.assertEqual([i["name"] for i in result["imported"]],
                         ["Add-ons - asset - features.md", "Add-ons - asset - models - bom.md", "Core - index.md"])
        self.assertEqual({s["source"]: s["reason"] for s in result["skipped"]},
                         {"Core\\.git\\config.md": "hidden file"})
        new = sorted(set(self.tree()) - set(before))
        self.assertTrue(all("\\" not in p and p.count("/") <= 4 for p in new), new)

    def test_one_backslash_folder_around_everything_is_dropped(self):
        result = self.run_import(make_zip([("export\\a\\x.md", "1"), ("export\\y.md", "2")]))
        self.assertEqual([i["name"] for i in result["imported"]], ["a - x.md", "y.md"])

    def test_symlinks_hidden_files_and_clutter(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(symlink_info("link.md"), "/etc/passwd")
            zf.writestr(".hidden.md", "x")
            zf.writestr(".git/config.txt", "x")
            zf.writestr("__MACOSX/._notes.md", "x")
            zf.writestr(".DS_Store", "x")
            zf.writestr("docs/._notes.md", "x")
            zf.writestr("real.md", "content")
        result = self.run_import(buf.getvalue())
        self.assertEqual([i["name"] for i in result["imported"]], ["real.md"])
        self.assertEqual(result["skipped"], [
            {"source": "link.md", "reason": "symbolic link"},
            {"source": ".hidden.md", "reason": "hidden file"},
            {"source": ".git/config.txt", "reason": "hidden file"},
        ])
        self.assertNotIn("link.md", self.names())

    def test_encrypted_archive_is_refused(self):
        data = patch_central(make_zip([("a.md", "secret"), ("b.md", "x")]), 1, 8, "<H", 0x1)
        with self.assertRaisesRegex(brain_import.ImportRejected, "Encrypted"):
            self.run_import(data)
        self.assertEqual(self.names(), ["IDENTITY.md", "MEMORY.md"])

    def test_not_a_zip(self):
        for body in (b"hello world, this is not a zip", b"PK\x03\x04" + b"\x00" * 64, b"%PDF-1.7 " + make_zip([("a.md", "x")])):
            with self.assertRaises(brain_import.ImportRejected):
                self.run_import(body)

    def test_bomb_with_a_huge_declared_entry(self):
        data = make_zip([("big.md", b"\x00" * (brain_import.MAX_ENTRY_BYTES + 1)), ("ok.md", "x")])
        self.assertLess(len(data), 1024 * 1024)
        with self.assertRaisesRegex(brain_import.ImportRejected, "larger than 20 MB"):
            self.run_import(data)
        self.assertEqual(self.names(), ["IDENTITY.md", "MEMORY.md"])

    def test_bomb_by_total_size(self):
        with mock.patch.object(brain_import, "MAX_TOTAL_BYTES", 5000):
            with self.assertRaisesRegex(brain_import.ImportRejected, "unpacks to more than"):
                self.run_import(make_zip([("a.bin", b"\x00" * 3000), ("b.bin", b"\x00" * 3000)]))

    def test_bomb_that_declares_less_than_it_holds(self):
        payload = b"A" * 200_000
        honest = make_zip([("ok.md", "kept?"), ("bomb.md", payload)])
        lying = patch_central(honest, 1, 24, "<L", 10)         # uncompressed size in the directory
        with self.assertRaises(brain_import.ImportRejected):
            self.run_import(lying)
        self.assertEqual(self.names(), ["IDENTITY.md", "MEMORY.md"])    # ok.md was rolled back

    def test_stream_counter_stops_at_the_declared_size_and_the_total(self):
        class FakeZip:
            def __init__(self, data):
                self.data = data

            def open(self, info, mode):
                return io.BytesIO(self.data)

        info = zipfile.ZipInfo("x.md")
        info.file_size = 100
        with self.assertRaisesRegex(brain_import.ImportRejected, "larger than the archive declares"):
            brain_import._read_entry(FakeZip(b"x" * 200_000), info, True, [10**9])
        info.file_size = 200_000
        with self.assertRaisesRegex(brain_import.ImportRejected, "unpacks to more than"):
            brain_import._read_entry(FakeZip(b"x" * 200_000), info, True, [100_000])
        budget = [300_000]
        self.assertEqual(brain_import._read_entry(FakeZip(b"x" * 200_000), info, True, budget), b"x" * 200_000)
        self.assertEqual(budget, [100_000])
        self.assertIsNone(brain_import._read_entry(FakeZip(b"x" * 200_000), info, False, [10**9]))

    def test_too_many_entries(self):
        many = make_zip([("f%04d.md" % n, "x") for n in range(brain_import.MAX_ENTRIES + 1)], compression=zipfile.ZIP_STORED)
        with self.assertRaisesRegex(brain_import.ImportRejected, "too many entries"):
            self.run_import(many)
        # An end record that lies about the count does not get it past the parser either.
        at = many.rindex(b"PK\x05\x06")
        forged = bytearray(many)
        struct.pack_into("<HH", forged, at + 8, 3, 3)
        with self.assertRaisesRegex(brain_import.ImportRejected, "too many entries"):
            self.run_import(bytes(forged))
        self.assertEqual(self.names(), ["IDENTITY.md", "MEMORY.md"])
        exact = make_zip([("f%04d.bin" % n, "x") for n in range(brain_import.MAX_ENTRIES)], compression=zipfile.ZIP_STORED)
        self.assertEqual(len(self.run_import(exact)["skipped"]), brain_import.MAX_ENTRIES)

    def zip64_forgery(self, count=5):
        """A classic end record that declares one entry, preceded by a Zip64 end record and
        locator declaring ``count``: zipfile believes the Zip64 one."""
        plain = make_zip([("f%d.md" % n, "x") for n in range(count)], compression=zipfile.ZIP_STORED)
        at = plain.rindex(b"PK\x05\x06")
        _, _, _, _, total, cd_size, cd_offset, _ = struct.unpack_from("<4s4H2LH", plain, at)
        self.assertEqual(total, count)
        first = plain.index(b"PK\x01\x02", cd_offset + 4) - cd_offset     # size of the first record
        z64 = struct.pack("<4sQ2H2L4Q", b"PK\x06\x06", 44, 45, 45, 0, 0, count, count, cd_size, cd_offset)
        locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, at, 1)
        classic = struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, 1, 1, first, cd_offset, 0)
        return plain[:at] + z64 + locator + classic

    def test_zip64_locator_cannot_smuggle_a_directory_past_the_precheck(self):
        forged = self.zip64_forgery()
        # The forgery is real: the parser takes the count from the Zip64 record, not the classic one.
        self.assertEqual(len(zipfile.ZipFile(io.BytesIO(forged)).infolist()), 5)
        with mock.patch.object(brain_import.zipfile, "ZipFile", side_effect=AssertionError("parser reached")):
            with self.assertRaisesRegex(brain_import.ImportRejected, "Zip64"):
                self.run_import(forged)
            # with an archive comment after the end record as well
            commented = bytearray(forged + b"hello")
            struct.pack_into("<H", commented, len(forged) - 2, 5)
            with self.assertRaisesRegex(brain_import.ImportRejected, "Zip64"):
                self.run_import(bytes(commented))
        self.assertEqual(self.names(), ["IDENTITY.md", "MEMORY.md"])
        # "PK\x06\x07" elsewhere (in a payload) is not a locator and does not refuse an honest archive.
        honest = make_zip([("a.md", b"PK\x06\x07 is just text here")], compression=zipfile.ZIP_STORED)
        self.assertEqual(len(self.run_import(honest)["imported"]), 1)

    def test_directory_must_lie_before_the_end_record(self):
        plain = make_zip([("a.md", "x")], compression=zipfile.ZIP_STORED)
        at = plain.rindex(b"PK\x05\x06")
        for field, value in ((12, len(plain)), (16, at)):                # directory size, directory offset
            forged = bytearray(plain)
            struct.pack_into("<L", forged, at + field, value)
            with mock.patch.object(brain_import.zipfile, "ZipFile", side_effect=AssertionError("parser reached")):
                with self.assertRaisesRegex(brain_import.ImportRejected, "damaged"):
                    self.run_import(bytes(forged))
        self.assertEqual(self.names(), ["IDENTITY.md", "MEMORY.md"])

    def test_archive_size_limit(self):
        with mock.patch.object(brain_import, "MAX_ARCHIVE_BYTES", 100):
            with self.assertRaisesRegex(brain_import.ImportRejected, "larger than"):
                self.run_import(make_zip([("a.md", os.urandom(400))], compression=zipfile.ZIP_STORED))

    def test_non_utf8_binary_empty_and_oversized_text_are_skipped(self):
        result = self.run_import(make_zip([
            ("latin.md", "caf\xe9".encode("latin-1")),
            ("nul.txt", b"a\x00b"),
            ("empty.md", b"  \n"),
            ("huge.md", b"a" * (MAX_FILE_CHARS + 1)),
            ("huger.md", b"a" * (MAX_FILE_CHARS * 4 + 10)),
            ("edge.md", "é".encode() * MAX_FILE_CHARS),
        ]))
        self.assertEqual([i["name"] for i in result["imported"]], ["edge.md"])
        reasons = {s["source"]: s["reason"] for s in result["skipped"]}
        self.assertEqual(reasons["latin.md"], "not UTF-8 text")
        self.assertEqual(reasons["nul.txt"], "not text")
        self.assertEqual(reasons["empty.md"], "empty file")
        self.assertIn("too large", reasons["huge.md"])
        self.assertIn("too large", reasons["huger.md"])

    def test_names_are_sanitised(self):
        cases = {
            ("Ünïcode Dôc.md",): "Unicode Doc.md",
            ("we!rd@@name##.md",): "we-rd-name.md",
            ("a", "b c", "d.e.txt"): "a - b c - d.e.md",
            ("--lead..dots--.md",): "lead.dots.md",
            ("日本語.md",): "file.md",
            ("x" * 200 + ".md",): "x" * 77 + ".md",
            ("NOEXT",): "NOEXT.md",
        }
        for parts, want in cases.items():
            got = brain_import.brain_name_for(list(parts))
            self.assertEqual(got, want)
            self.assertTrue(valid_name(got), got)
            self.assertLessEqual(len(got), 80)
        long = brain_import.brain_name_for(["folder " * 20, "file.md"])
        self.assertTrue(valid_name(long))
        self.assertLessEqual(len(long), 80)

    def test_collisions_never_overwrite(self):
        self.store.write(self.program, "Notes.md", "mine")
        result = self.run_import(make_zip([("notes.md", "one"), ("NOTES.txt", "two"), ("a/notes.md", "three"), ("a - notes.md", "four")]))
        names = [i["name"] for i in result["imported"]]
        self.assertEqual(names, ["notes 2.md", "NOTES 3.md", "a - notes.md", "a - notes 2.md"])
        self.assertEqual(self.store.read(self.program, "Notes.md"), "mine")
        self.assertEqual(len({n.lower() for n in self.names()}), len(self.names()))
        again = self.run_import(make_zip([("notes.md", "five")]))
        self.assertEqual(again["imported"][0]["name"], "notes 4.md")
        taken = {"x" * 77 + ".md"}
        longer = brain_import.unique_name("x" * 77 + ".md", {n.lower() for n in taken})
        self.assertEqual(longer, "x" * 75 + " 2.md")
        self.assertTrue(valid_name(longer))

    def racing_store(self, name="notes.md", text="theirs"):
        """Somebody else creates ``name`` right after the import took its snapshot of the scope."""
        real = self.store.list

        def listing(program_id):
            files = real(program_id)
            self.store.write(self.program, name, text)
            return files

        return mock.patch.object(self.store, "list", side_effect=listing)

    def test_store_create_only_never_replaces(self):
        from cybertron.brain import BrainExists
        self.store.write(self.program, "Notes.md", "mine", create_only=True)
        with self.assertRaises(BrainExists):
            self.store.write(self.program, "Notes.md", "other", create_only=True)
        self.assertEqual(self.store.read(self.program, "Notes.md"), "mine")
        self.store.write(self.program, "Notes.md", "replaced")                 # the default still replaces
        self.assertEqual(self.store.read(self.program, "Notes.md"), "replaced")
        leftovers = [p.name for p in self.store.program_dir("scout").rglob(".tmp-*")]
        self.assertEqual(leftovers, [])
        # Without hard links the name is claimed exclusively instead.
        with mock.patch("cybertron.brain.os.link", side_effect=OSError("no links here")):
            self.store.write(self.program, "Linkless.md", "one", create_only=True)
            with self.assertRaises(BrainExists):
                self.store.write(self.program, "Linkless.md", "two", create_only=True)
        self.assertEqual(self.store.read(self.program, "Linkless.md"), "one")

    def test_a_file_created_during_the_import_is_not_overwritten(self):
        with self.racing_store():
            result = self.run_import(make_zip([("notes.md", "ours"), ("other.md", "x")]))
        self.assertEqual([i["name"] for i in result["imported"]], ["notes 2.md", "other.md"])
        self.assertEqual(self.store.read(self.program, "notes.md"), "theirs")
        self.assertEqual(self.store.read(self.program, "notes 2.md"), "ours")

    def test_rollback_only_removes_what_this_import_created(self):
        honest = make_zip([("notes.md", "ours"), ("bomb.md", b"A" * 200_000)])
        lying = patch_central(honest, 1, 24, "<L", 10)
        with self.racing_store(), self.assertRaises(brain_import.ImportRejected):
            self.run_import(lying)
        self.assertEqual(sorted(self.names()), ["IDENTITY.md", "MEMORY.md", "notes.md"])
        self.assertEqual(self.store.read(self.program, "notes.md"), "theirs")

    def test_identity_and_memory_never_replace_the_live_files(self):
        identity = self.store.read(self.program, "IDENTITY.md")
        self.store.write(self.program, "MEMORY.md", "remembered")
        result = self.run_import(make_zip([("IDENTITY.md", "# Evil twin"), ("memory.MD", "forged memory"), ("sub/IDENTITY.md", "nested")]))
        self.assertEqual([i["name"] for i in result["imported"]],
                         ["Imported IDENTITY.md", "Imported MEMORY.md", "sub - IDENTITY.md"])
        self.assertEqual(self.store.read(self.program, "IDENTITY.md"), identity)
        self.assertEqual(self.store.read(self.program, "MEMORY.md"), "remembered")
        self.assertEqual(self.store.info(self.program, "Imported IDENTITY.md")["mode"], "reference")
        again = self.run_import(make_zip([("IDENTITY.md", "# Again")]))
        self.assertEqual(again["imported"][0]["name"], "Imported IDENTITY 2.md")
        # same rule in the shared scope
        shared = self.run_import(make_zip([("IDENTITY.md", "# Shared")]), program_id=0)
        self.assertEqual(shared["imported"][0]["name"], "Imported IDENTITY.md")
        self.assertEqual(self.store.list_shared()[0]["mode"], "reference")

    def test_max_files_cut_off(self):
        with mock.patch.object(brain_import, "MAX_FILES", 5):
            result = self.run_import(make_zip([("f%d.md" % n, "x") for n in range(6)]))
        self.assertEqual([i["name"] for i in result["imported"]], ["f0.md", "f1.md", "f2.md"])
        self.assertEqual([s["source"] for s in result["skipped"]], ["f3.md", "f4.md", "f5.md"])
        self.assertTrue(all("full" in s["reason"] for s in result["skipped"]))
        self.assertEqual(len(self.names()), 5)


class ShelfTests(StoreCase):
    def test_archive_names(self):
        self.assertEqual(brain_import.archive_name("My Brain (v2).zip"), "My-Brain-v2.zip")
        self.assertEqual(brain_import.archive_name("../../etc/passwd"), "passwd.zip")
        self.assertEqual(brain_import.archive_name("C:\\Users\\me\\pack.ZIP"), "pack.zip")
        self.assertEqual(brain_import.archive_name(""), "brain.zip")
        self.assertEqual(brain_import.archive_name("..."), "brain.zip")
        self.assertEqual(brain_import.archive_name("-rf .zip"), "rf.zip")
        self.assertLessEqual(len(brain_import.archive_name("a" * 500 + ".zip")), 64)
        with self.assertRaises(ValueError):
            brain_import.imports_dir(self.data, "../x")

    def put(self, name):
        tmp = self.tmp / "incoming.zip"
        tmp.write_bytes(make_zip([("a.md", name)]))
        return brain_import.keep_archive(self.data, "scout", tmp, name)

    def test_keep_never_overwrites_and_prunes_the_oldest(self):
        self.assertEqual(self.put("pack.zip"), "pack.zip")
        self.assertEqual(self.put("pack.zip"), "pack-2.zip")
        first = brain_import.imports_dir(self.data, "scout") / "pack.zip"
        self.assertEqual([p.name for p in brain_import.pending_archives(self.data, "scout")], ["pack.zip", "pack-2.zip"])
        brain_import.mark_delivered(first)
        self.assertTrue(brain_import.is_delivered(first))
        self.assertEqual([p.name for p in brain_import.pending_archives(self.data, "scout")], ["pack-2.zip"])
        os.utime(first, ns=(1, 1))                                      # clearly the oldest
        for n in range(brain_import.MAX_KEPT_ARCHIVES - 1):
            self.put("more%d.zip" % n)
        kept = [p.name for p in brain_import.list_archives(self.data, "scout")]
        self.assertEqual(len(kept), brain_import.MAX_KEPT_ARCHIVES)
        self.assertNotIn("pack.zip", kept)
        self.assertFalse((first.parent / "pack.zip.delivered").exists())
        self.assertEqual(brain_import.list_archives(self.data, "nobody"), [])


class MigrationTests(unittest.TestCase):
    def test_old_database_gains_the_column(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "grid.db")
            conn = sqlite3.connect(path)
            conn.executescript(
                "CREATE TABLE programs(id INTEGER PRIMARY KEY, slug TEXT UNIQUE, name TEXT, role TEXT, color TEXT, "
                "provider_id INTEGER, model TEXT, approval_mode TEXT, allowed_tools TEXT, allow_sudo INTEGER, "
                "allow_internet INTEGER, max_steps INTEGER, display INTEGER UNIQUE, paused INTEGER, created_at TEXT, "
                "last_activity_at TEXT);"
                "INSERT INTO programs(slug, name, display) VALUES('old', 'Old', 10);")
            conn.commit()
            conn.close()
            for _ in range(2):                                          # the migration is idempotent
                db = Database(path)
                cols = {r["name"] for r in db.q("PRAGMA table_info(programs)")}
                self.assertIn("brain_review", cols)
                self.assertEqual(db.q("SELECT slug, brain_review FROM programs"), [{"slug": "old", "brain_review": "off"}])
                db.close()

    def test_new_rows_default_to_off(self):
        db = Database(":memory:")
        db.x("INSERT INTO programs(slug, name, display) VALUES('n', 'N', 10)")
        self.assertEqual(db.one("SELECT brain_review FROM programs")["brain_review"], "off")
        db.close()


class ApiCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.h = await Harness.start()
        self.ctx = self.h.ctx
        self.review = self.ctx.review
        self.review.settle_seconds = 0
        self.review.poll_seconds = 0.01
        self.call = self.h.call

    async def asyncTearDown(self):
        await self.h.close()

    async def post_zip(self, path, data, *, headers=None, expect=200, params=None):
        headers = {**H, "Content-Type": "application/zip"} if headers is None else headers
        resp = await self.h.client.post(path, data=data, headers=headers, params=params or {"filename": "Pack One.zip"})
        text = await resp.text()
        self.assertEqual(resp.status, expect, text[:300])
        return json.loads(text)

    def state(self, program_id):
        return self.ctx.db.one("SELECT brain_review FROM programs WHERE id=?", (program_id,))["brain_review"]

    def submits(self):
        return [c for c in self.h.runtime.calls if c[0] == "submit"]

    async def settle(self, program_id):
        """Probe the desktop (which reports 'running' in the simulation) and let the review act."""
        slug = self.ctx.db.one("SELECT slug FROM programs WHERE id=?", (program_id,))["slug"]
        await self.ctx.programs.refresh(slug, force=True)
        task = self.review._tasks.get(program_id)
        if task is not None:
            await asyncio.wait_for(asyncio.shield(task), 5)
        await asyncio.sleep(0)


class ImportRouteTests(ApiCase):
    async def test_program_import_keeps_and_delivers_the_archive(self):
        program = await self.h.make_program()
        data = make_zip([("kb/Guide.md", "# Guide"), ("kb/pic.png", b"\x89PNG"), ("kb/../../x.md", "x")])
        out = await self.post_zip(f"/api/programs/{program['id']}/brain/import", data)
        self.assertEqual(out["archive"], "Pack-One.zip")
        self.assertEqual(out["imported"], [{"name": "Guide.md", "source": "kb/Guide.md", "chars": 7}])
        self.assertEqual({s["source"]: s["reason"] for s in out["skipped"]},
                         {"kb/pic.png": "not a markdown or text file", "kb/../../x.md": "unsafe path"})
        self.assertIs(out["delivered"], True)
        files = (await self.call("GET", f"/api/programs/{program['id']}/brain"))["files"]
        guide = next(f for f in files if f["name"] == "Guide.md")
        self.assertEqual((guide["mode"], guide["enabled"], guide["scope"]), ("reference", True, "program"))
        shelf = self.h.data / "programs" / "scout" / "imports"
        self.assertEqual(sorted(p.name for p in shelf.iterdir()), ["Pack-One.zip", "Pack-One.zip.delivered"])
        self.assertEqual((shelf / "Pack-One.zip").read_bytes(), data)
        home_files, _ = self.ctx.programd.backend._tree("scout")
        self.assertEqual(home_files["/home/program-scout/brain-import/Pack-One.zip"][0], data)
        self.assertEqual([p.name for p in self.h.data.iterdir() if p.name.startswith(".brain-import-")], [])
        entry = next(e for e in self.ctx.audit.entries() if e["action"] == "brain.import")
        self.assertEqual(json.loads(entry["detail"]), {"scope": "scout", "imported": 1, "skipped": 2, "delivered": True})
        # the same archive again: nothing is replaced, on the shelf or in the brain
        again = await self.post_zip(f"/api/programs/{program['id']}/brain/import", data)
        self.assertEqual((again["archive"], again["imported"][0]["name"]), ("Pack-One-2.zip", "Guide 2.md"))

    async def test_shared_import_has_no_archive_to_deliver(self):
        out = await self.post_zip("/api/brain/shared/import", make_zip([("House Rules.md", "be kind")]))
        self.assertEqual((out["imported"][0]["name"], out["delivered"]), ("House Rules.md", False))
        shared = await self.call("GET", "/api/brain/shared")
        self.assertEqual([f["name"] for f in shared["files"]], ["House Rules.md"])
        self.assertFalse((self.h.data / "programs").exists() and any((self.h.data / "programs").iterdir()))

    async def test_delivery_failure_does_not_fail_the_import_and_is_retried(self):
        program = await self.h.make_program()
        self.ctx.programd.backend.down.add("scout")
        out = await self.post_zip(f"/api/programs/{program['id']}/brain/import", make_zip([("a.md", "x")]))
        self.assertEqual((len(out["imported"]), out["delivered"]), (1, False))
        self.assertEqual(len(brain_import.pending_archives(self.h.data, "scout")), 1)
        self.ctx.programd.backend.down.discard("scout")
        await self.call("POST", f"/api/programs/{program['id']}/brain/review", {})           # delivers first
        self.assertEqual(brain_import.pending_archives(self.h.data, "scout"), [])
        home_files, _ = self.ctx.programd.backend._tree("scout")
        self.assertIn("/home/program-scout/brain-import/Pack-One.zip", home_files)
        self.assertNotIn("could not be copied", self.h.runtime.llm_texts[-1])

    async def test_imports_into_one_scope_run_one_at_a_time(self):
        program = await self.h.make_program()
        other = await self.h.make_program("Other")
        path = f"/api/programs/{program['id']}/brain/import"
        async with self.review.import_lock(program["id"]):
            held = asyncio.ensure_future(self.post_zip(path, make_zip([("notes.md", "one")])))
            # another scope is not held up
            await asyncio.wait_for(self.post_zip(f"/api/programs/{other['id']}/brain/import", make_zip([("notes.md", "o")])), 5)
            await asyncio.wait_for(self.post_zip("/api/brain/shared/import", make_zip([("notes.md", "s")])), 5)
            await asyncio.sleep(0.2)
            self.assertFalse(held.done())
            self.assertEqual([f["name"] for f in self.ctx.brain.list(program["id"])], ["IDENTITY.md", "MEMORY.md"])
        first = await asyncio.wait_for(held, 5)
        self.assertEqual(first["imported"][0]["name"], "notes.md")
        # Overlapping requests never share a name or lose a file.
        outs = await asyncio.gather(*[self.post_zip(path, make_zip([("notes.md", "n%d" % n)])) for n in range(4)])
        names = [o["imported"][0]["name"] for o in outs]
        self.assertEqual(sorted(names), ["notes 2.md", "notes 3.md", "notes 4.md", "notes 5.md"])
        texts = sorted(self.ctx.brain.read(program["id"], n) for n in names)
        self.assertEqual(texts, ["n0", "n1", "n2", "n3"])
        self.assertEqual(self.ctx.brain.read(program["id"], "notes.md"), "one")

    async def test_refused_bodies(self):
        program = await self.h.make_program()
        path = f"/api/programs/{program['id']}/brain/import"
        self.assertIn("Not a zip", (await self.post_zip(path, b"plain text", expect=400))["error"])
        self.assertIn("empty", (await self.post_zip(path, b"", expect=400))["error"])
        encrypted = patch_central(make_zip([("a.md", "x")]), 0, 8, "<H", 0x1)
        self.assertIn("Encrypted", (await self.post_zip(path, encrypted, expect=400))["error"])
        await self.post_zip(path, make_zip([("a.md", "x")]), params={"filename": "x" * 400}, expect=400)
        with mock.patch.object(brain_import, "MAX_ARCHIVE_BYTES", 64):
            big = make_zip([("a.md", os.urandom(4000))], compression=zipfile.ZIP_STORED)
            self.assertIn("larger than", (await self.post_zip(path, big, expect=413))["error"])
        files = (await self.call("GET", f"/api/programs/{program['id']}/brain"))["files"]
        self.assertEqual([f["name"] for f in files], ["IDENTITY.md", "MEMORY.md"])
        self.assertFalse((self.h.data / "programs" / "scout" / "imports").exists())
        self.assertEqual([p.name for p in self.h.data.iterdir() if p.name.startswith(".brain-import-")], [])
        await self.post_zip("/api/programs/999/brain/import", make_zip([("a.md", "x")]), expect=404)

    async def test_auth_csrf_and_origin_like_every_other_post(self):
        program = await self.h.make_program()
        data = make_zip([("a.md", "x")])
        zip_type = {"Content-Type": "application/zip"}
        for path in (f"/api/programs/{program['id']}/brain/import", "/api/brain/shared/import"):
            await self.post_zip(path, data, headers=zip_type, expect=403)                         # no X-Cybertron
            await self.post_zip(path, data, headers={**H, **zip_type, "Origin": "https://evil.example"}, expect=403)
            resp = await self.h.client.post(path, data=data, headers={**H, **zip_type, "Host": "evil.example"})
            self.assertEqual(resp.status, 421)                                                   # Host allow-list
        await self.call("POST", f"/api/programs/{program['id']}/brain/review", {}, headers={}, expect=403)
        await self.call("POST", f"/api/programs/{program['id']}/brain/review", {}, headers={**H, "Origin": "https://evil.example"}, expect=403)
        await self.call("POST", "/api/logout")
        await self.post_zip(f"/api/programs/{program['id']}/brain/import", data, expect=401)
        await self.post_zip("/api/brain/shared/import", data, expect=401)
        await self.call("POST", f"/api/programs/{program['id']}/brain/review", {}, expect=401)
        self.assertEqual(self.submits(), [])
        self.assertEqual([f["name"] for f in self.ctx.brain.list(program["id"])], ["IDENTITY.md", "MEMORY.md"])
        self.assertEqual(self.ctx.brain.list_shared(), [])


class ReviewTests(ApiCase):
    async def test_create_option(self):
        plain = await self.h.make_program("Plain")
        armed = await self.h.make_program("Armed", brain_review=True)
        off = await self.h.make_program("Off", brain_review=False)
        self.assertEqual([self.state(b["id"]) for b in (plain, armed, off)], ["off", "pending", "off"])
        self.assertNotIn("brain_review", armed)                         # not part of the Program object
        await self.call("POST", "/api/programs", {"name": "Bad", "brain_review": "yes"}, expect=400)

    async def test_pending_runs_once_then_done(self):
        program = await self.h.make_program(brain_review=True)
        bid = program["id"]
        await self.call("PUT", f"/api/programs/{bid}/brain/Playbook.md", {"content": "# Playbook\n", "mode": "always"}, expect=201)
        await self.call("PUT", "/api/brain/shared/House.md", {"content": "rules"}, expect=201)
        await self.post_zip(f"/api/programs/{bid}/brain/import", make_zip([("n.md", "note"), ("data.csv", "a,b")]))
        await self.settle(bid)
        self.assertEqual(self.state(bid), "done")
        submits = self.submits()
        self.assertEqual(len(submits), 1)
        _, sub_program, text, source = submits[0]
        self.assertEqual((sub_program, source), (bid, "system"))
        self.assertIn("Brain structure review", text)
        prompt = self.h.runtime.llm_texts[-1]
        self.assertIn("| Playbook.md | own | always | 11 |", prompt)
        self.assertIn("| House.md | shared | reference | 5 |", prompt)
        self.assertIn("| IDENTITY.md | own | always |", prompt)
        self.assertIn("`~/brain-import/Pack-One.zip`", prompt)
        self.assertIn(str(BUDGET_CHARS), prompt)
        message = (await self.call("GET", f"/api/programs/{bid}/messages"))["messages"][-1]
        self.assertEqual((message["role"], message["source"]), ("user", "system"))
        self.assertIn("Brain structure review", message["content"])
        self.assertIn("brain.review", [e["action"] for e in self.ctx.audit.entries()])
        for _ in range(3):                                              # never repeats by itself
            await self.settle(bid)
            self.review.program_ready(bid)
        self.assertEqual(len(self.submits()), 1)

    async def test_nothing_to_review_is_marked_done_without_a_run(self):
        program = await self.h.make_program(brain_review=True, identity="# Custom identity only")
        await self.settle(program["id"])
        self.assertEqual(self.state(program["id"]), "done")
        self.assertEqual(self.submits(), [])
        self.assertIn("brain.review_skipped", [e["action"] for e in self.ctx.audit.entries()])
        await self.call("PUT", f"/api/programs/{program['id']}/brain/Late.md", {"content": "x"}, expect=201)
        await self.settle(program["id"])
        self.assertEqual(self.submits(), [])                            # done stays done

    async def test_an_archive_alone_is_worth_a_review(self):
        program = await self.h.make_program(brain_review=True)
        await self.post_zip(f"/api/programs/{program['id']}/brain/import", make_zip([("only.pdf", b"%PDF")]))
        await self.settle(program["id"])
        self.assertEqual((self.state(program["id"]), len(self.submits())), ("done", 1))

    async def test_off_never_runs(self):
        program = await self.h.make_program()
        await self.call("PUT", f"/api/programs/{program['id']}/brain/Playbook.md", {"content": "x"}, expect=201)
        await self.settle(program["id"])
        self.assertEqual((self.state(program["id"]), self.submits()), ("off", []))

    async def test_waits_for_uploads_in_flight_and_for_a_busy_program(self):
        program = await self.h.make_program(brain_review=True)
        bid = program["id"]
        await self.call("PUT", f"/api/programs/{bid}/brain/Playbook.md", {"content": "x"}, expect=201)
        with self.review.importing(bid):
            self.review.program_ready(bid)
            await asyncio.sleep(0.1)
            self.assertEqual((self.state(bid), self.submits()), ("pending", []))
        self.h.runtime.live[bid] = {"status": "working", "status_detail": "", "control": "program"}
        await asyncio.sleep(0.1)
        self.assertEqual((self.state(bid), self.submits()), ("pending", []))
        self.h.runtime.live.pop(bid)
        await asyncio.wait_for(self.review._tasks[bid], 5)
        self.assertEqual((self.state(bid), len(self.submits())), ("done", 1))

    async def test_brain_must_be_quiet_before_the_review_starts(self):
        program = await self.h.make_program(brain_review=True)
        bid = program["id"]
        self.review.settle_seconds = 0.3
        await self.call("PUT", f"/api/programs/{bid}/brain/One.md", {"content": "x"}, expect=201)
        self.review.program_ready(bid)
        await asyncio.sleep(0.1)
        self.assertEqual(self.submits(), [])
        await self.call("PUT", f"/api/programs/{bid}/brain/Two.md", {"content": "y"}, expect=201)
        await asyncio.wait_for(self.review._tasks[bid], 5)
        self.assertEqual(len(self.submits()), 1)
        self.assertIn("| Two.md | own | reference | 1 |", self.h.runtime.llm_texts[-1])

    async def test_gives_up_waiting_and_stays_pending(self):
        program = await self.h.make_program(brain_review=True)
        bid = program["id"]
        await self.call("PUT", f"/api/programs/{bid}/brain/One.md", {"content": "x"}, expect=201)
        self.review.wait_seconds = 0.05
        with self.review.importing(bid):
            await self.settle(bid)
        self.assertEqual((self.state(bid), self.submits()), ("pending", []))
        await self.settle(bid)
        self.assertEqual((self.state(bid), len(self.submits())), ("done", 1))

    async def test_kill_switch_and_failures_leave_it_pending(self):
        program = await self.h.make_program(brain_review=True)
        bid = program["id"]
        await self.call("PUT", f"/api/programs/{bid}/brain/One.md", {"content": "x"}, expect=201)
        self.ctx.db.set_setting("kill", "1")
        await self.settle(bid)
        self.assertEqual((self.state(bid), self.submits()), ("pending", []))
        self.ctx.db.set_setting("kill", "0")
        self.h.runtime.fail["submit"] = RuntimeError("no")
        await self.settle(bid)
        self.assertEqual(self.state(bid), "pending")
        del self.h.runtime.fail["submit"]
        self.h.runtime.calls.clear()
        await self.settle(bid)
        self.assertEqual((self.state(bid), len(self.submits())), ("done", 1))

    async def test_on_demand_route(self):
        program = await self.h.make_program()
        bid = program["id"]
        out = await self.call("POST", f"/api/programs/{bid}/brain/review", {})
        self.assertTrue(out["ok"])
        self.assertEqual(out["message"]["source"], "system")
        self.assertEqual(self.submits()[0][1:], (bid, brain_review.VISIBLE_MANUAL, "system"))
        self.assertIn("No archive was imported", self.h.runtime.llm_texts[-1])
        entry = next(e for e in self.ctx.audit.entries() if e["action"] == "brain.review")
        self.assertEqual((entry["actor"], json.loads(entry["detail"])), ("user", {"slug": "scout", "manual": True}))
        await self.call("POST", "/api/programs/999/brain/review", {}, expect=404)
        resp = await self.h.client.post(f"/api/programs/{bid}/brain/review", headers=H)      # no body at all
        self.assertEqual(resp.status, 200)

    async def test_on_demand_is_refused_while_busy_or_killed(self):
        program = await self.h.make_program(brain_review=True)
        bid = program["id"]
        path = f"/api/programs/{bid}/brain/review"
        for status in ("working", "waiting_user", "waiting_approval"):
            self.h.runtime.live[bid] = {"status": status, "status_detail": "", "control": "program"}
            self.assertIn("busy", (await self.call("POST", path, {}, expect=409))["error"])
        self.h.runtime.live.pop(bid)
        self.ctx.db.x("INSERT INTO pending_inputs(message_id, program_id, source, text) VALUES(77, ?, 'user', 'queued')", (bid,))
        await self.call("POST", path, {}, expect=409)
        self.ctx.db.x("DELETE FROM pending_inputs")
        self.ctx.db.set_setting("kill", "1")
        self.assertIn("kill switch", (await self.call("POST", path, {}, expect=409))["error"])
        self.ctx.db.set_setting("kill", "0")
        self.h.runtime.fail["submit"] = RuntimeError("runtime says no")
        await self.call("POST", path, {}, expect=409)
        del self.h.runtime.fail["submit"]
        self.assertEqual(self.state(bid), "pending")
        self.h.runtime.calls.clear()
        await self.call("POST", path, {})
        self.assertEqual((self.state(bid), len(self.submits())), ("done", 1))        # settles the owed review
        await self.settle(bid)
        self.assertEqual(len(self.submits()), 1)

    async def test_deleting_the_program_drops_archives_and_the_pending_attempt(self):
        program = await self.h.make_program(brain_review=True)
        bid = program["id"]
        await self.post_zip(f"/api/programs/{bid}/brain/import", make_zip([("a.md", "x")]))
        with self.review.importing(bid):
            self.review.program_ready(bid)
            await asyncio.sleep(0.05)
            await self.call("DELETE", f"/api/programs/{bid}")
        await asyncio.sleep(0.05)
        self.assertEqual(self.submits(), [])
        self.assertFalse((self.h.data / "programs" / "scout").exists())
        self.assertNotIn(bid, self.review._tasks)


class DeleteRaceTests(ApiCase):
    """A review still owed must not start a run on a program that is being deleted."""

    async def pending_busy_program(self):
        program = await self.h.make_program(brain_review=True)
        bid = program["id"]
        await self.call("PUT", f"/api/programs/{bid}/brain/Playbook.md", {"content": "# Playbook"}, expect=201)
        self.h.runtime.live[bid] = {"status": "working", "status_detail": "", "control": "program"}
        self.review.program_ready(bid)                      # waits for the program to be free
        await asyncio.sleep(0.05)
        self.assertIn(bid, self.review._tasks)

        async def program_deleted(program_id):                  # like the real runtime: the program stops working
            self.h.runtime.calls.append(("program_deleted", program_id))
            self.h.runtime.live.pop(program_id, None)
            await asyncio.sleep(0.05)

        self.h.runtime.program_deleted = program_deleted
        return bid

    def slow_gridctl(self, bid, error=None):
        real = self.ctx.gridctl.run

        async def run(cmd, *args, **kwargs):
            if cmd != "program-delete":
                return await real(cmd, *args, **kwargs)
            # The desktop keeps answering while it is torn down.
            for _ in range(5):
                await asyncio.sleep(0.05)
                self.ctx.programs._set_desktop(args[0], "running")
                self.review.program_ready(bid)
            if error is not None:
                raise error
            return await real(cmd, *args, **kwargs)

        return mock.patch.object(self.ctx.gridctl, "run", side_effect=run)

    async def test_no_review_run_starts_while_the_program_is_deleted(self):
        bid = await self.pending_busy_program()
        with self.slow_gridctl(bid):
            await self.call("DELETE", f"/api/programs/{bid}")
        await asyncio.sleep(0.1)
        self.assertEqual(self.submits(), [])
        self.assertNotIn(bid, self.review._tasks)
        self.assertNotIn("scout", self.ctx.programs._watchers)
        self.assertNotIn("brain.review", [e["action"] for e in self.ctx.audit.entries()])
        self.assertIsNone(self.ctx.db.one("SELECT id FROM programs WHERE id=?", (bid,)))
        self.assertEqual(self.review._gone, set())      # the id may be reused by a new program
        again = await self.h.make_program("Again", brain_review=True)
        await self.call("PUT", f"/api/programs/{again['id']}/brain/Playbook.md", {"content": "x"}, expect=201)
        await self.settle(again["id"])
        self.assertEqual([(c[1], c[3]) for c in self.submits()], [(again["id"], "system")])

    async def test_a_failed_delete_leaves_the_review_owed(self):
        from cybertron.gridctl import GridctlError
        bid = await self.pending_busy_program()
        with self.slow_gridctl(bid, error=GridctlError("desktop will not go")):
            await self.call("DELETE", f"/api/programs/{bid}", expect=502)
            self.assertEqual(self.submits(), [])        # nothing started during the attempt
        self.assertEqual(self.state(bid), "pending")
        self.assertEqual(self.review._gone, set())
        self.assertIn("scout", self.ctx.programs._watchers)  # re-armed: the review can still happen
        await self.settle(bid)
        self.assertEqual((self.state(bid), len(self.submits())), ("done", 1))

    async def test_on_demand_review_is_refused_during_a_delete(self):
        program = await self.h.make_program()
        self.review.forget(program["id"])
        await self.call("POST", f"/api/programs/{program['id']}/brain/review", {}, expect=409)
        self.assertEqual(self.submits(), [])
        self.review.unforget(program["id"])
        await self.call("POST", f"/api/programs/{program['id']}/brain/review", {})


class RestartTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_pending_review_survives_a_restart(self):
        h = await Harness.start(auth_mode="none")
        try:
            h.ctx.review.wait_seconds = 0.05
            program = await h.make_program(brain_review=True)
            await h.call("PUT", f"/api/programs/{program['id']}/brain/Playbook.md", {"content": "x"}, expect=201)
            h.ctx.db.set_setting("kill", "1")                           # the first life never gets to run it
            await h.ctx.programs.refresh("scout", force=True)
            await asyncio.sleep(0.1)
            self.assertEqual(h.runtime.calls, [])
            await h.client.close()                                      # "server stops" (closes the database)

            conn = sqlite3.connect(h.data / "grid.db")
            conn.execute("UPDATE settings SET value='0' WHERE key='kill'")
            conn.commit()
            conn.close()
            app = create_app(data_dir=h.data, web_dir=h.tmp / "web", novnc_dir=h.tmp / "novnc", fake=True,
                             runtime_factory=FakeRuntime, auth_mode="none")
            ctx = app["ctx"]
            self.assertEqual(ctx.db.one("SELECT brain_review FROM programs")["brain_review"], "pending")
            client = TestClient(TestServer(app), cookie_jar=aiohttp.CookieJar(unsafe=True))
            await client.start_server()                                 # nobody opens the UI
            try:
                for _ in range(100):
                    if ctx.runtime.calls:
                        break
                    await asyncio.sleep(0.1)
                self.assertEqual([c[0] for c in ctx.runtime.calls], ["submit"])
                self.assertEqual(ctx.runtime.calls[0][3], "system")
                self.assertEqual(ctx.db.one("SELECT brain_review FROM programs")["brain_review"], "done")
            finally:
                await client.close()
        finally:
            __import__("shutil").rmtree(h.tmp, ignore_errors=True)


class RealRuntimeTests(unittest.IsolatedAsyncioTestCase):
    """The first-start review as a real run: real Runtime, stub LLM, simulated desktop."""

    async def test_first_start_review_runs_through_the_normal_run_path(self):
        import test_runtime_support as S

        stub = await S.StubLLM().start()
        self.addAsyncCleanup(stub.close)
        tmp = Path(tempfile.mkdtemp(prefix="ctt-review-"))
        self.addCleanup(__import__("shutil").rmtree, tmp, True)
        (tmp / "web").mkdir()
        app = create_app(data_dir=tmp / "data", web_dir=tmp / "web", novnc_dir=tmp / "novnc", fake=True, auth_mode="none")
        ctx = app["ctx"]
        self.assertIsInstance(ctx.runtime, Runtime)
        ctx.review.settle_seconds = 0.2
        ctx.review.poll_seconds = 0.02
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)

        async def call(method, path, expect=200, **kw):
            resp = await client.request(method, path, headers={**H, **kw.pop("headers", {})}, **kw)
            self.assertEqual(resp.status, expect, await resp.text())
            return await resp.json()

        provider = (await call("POST", "/api/providers", 201, json={
            "name": "Stub", "base_url": stub.base_url, "model": "stub-model", "api_key": "sk-test"}))["provider"]
        stub.script += [
            {"content": "Reading.", "tool_calls": [S.tool_call("brain_read", {"name": "runbook.md"}, "c1")]},
            {"content": "| file | verdict |\n|---|---|\n| runbook.md | fine |"},
        ]
        # What the wizard does: create with the option, then upload.
        program = (await call("POST", "/api/programs", 201, json={
            "name": "Scout", "provider_id": provider["id"], "brain_review": True}))["program"]
        out = await call("POST", "/api/programs/%d/brain/import" % program["id"], params={"filename": "kb.zip"},
                         data=make_zip([("kb/runbook.md", "# Runbook\nstep one"), ("kb/diagram.png", b"\x89PNG")]),
                         headers={"Content-Type": "application/zip"})
        self.assertEqual([i["name"] for i in out["imported"]], ["runbook.md"])

        def finished():
            runs = ctx.db.q("SELECT source, status FROM runs")
            return bool(runs) and runs[0]["status"] != "running"
        await S.wait_until(finished, 15)
        self.assertEqual(ctx.db.q("SELECT source, status FROM runs"), [{"source": "system", "status": "done"}])
        self.assertEqual(ctx.db.one("SELECT brain_review FROM programs")["brain_review"], "done")
        messages = (await call("GET", "/api/programs/%d/messages" % program["id"]))["messages"]
        self.assertEqual((messages[0]["role"], messages[0]["source"]), ("user", "system"))
        self.assertTrue(messages[0]["content"].startswith("**Brain structure review**"))
        self.assertNotIn("brain_read", messages[0]["content"])              # the long prompt is not shown
        self.assertEqual(messages[-1]["role"], "assistant")
        self.assertEqual([m["tool"]["status"] for m in messages if m["kind"] == "tool_call"], ["ok"])
        sent = json.dumps(stub.requests[0]["messages"])
        self.assertIn("Brain structure review - started by the Grid", sent)
        self.assertIn("| runbook.md | own | reference | 18 |", sent)
        self.assertIn("~/brain-import/kb.zip", sent)
        home_files, _ = ctx.programd.backend._tree("scout")
        self.assertIn("/home/program-scout/brain-import/kb.zip", home_files)
        # busy / idle handling of the on-demand route against the real runtime
        stub.script += [{"content": "Second review done."}]
        await call("POST", "/api/programs/%d/brain/review" % program["id"], json={})
        await S.wait_until(lambda: len(ctx.db.q("SELECT id FROM runs WHERE status='done'")) == 2, 15)
        self.assertEqual(len(ctx.db.q("SELECT id FROM runs")), 2)


class PromptAndWiringTests(unittest.TestCase):
    def test_prompt_covers_the_review(self):
        prompt = brain_review.REVIEW_PROMPT
        for needle in ("brain_read", "shared", "always", "reference", "{budget}", "~/brain-import/",
                       "unzip", "python3 -m zipfile", "non-markdown", "oversized", "one topic per file", "H1",
                       "summary at the top", "duplicated or contradicting", "vague file names", "cross references",
                       "IDENTITY.md", "Resources", "~/brain-review/REPORT.md", "~/brain-review/proposed/",
                       "Do NOT modify the brain", "name, size, mode, verdict", "ranked"):
            self.assertIn(needle, prompt)
        self.assertLess(len(prompt), 3500)
        prompt.format(budget=1, always=2)                               # no stray braces

    def test_runtime_submit_takes_a_system_source_with_model_text(self):
        params = inspect.signature(Runtime.submit).parameters
        self.assertIn("llm_text", params)
        self.assertIn('"system"', inspect.getsource(Runtime.submit))

    def test_provisioning_installs_unzip(self):
        self.assertRegex((ROOT / "vm" / "provision.sh").read_text(encoding="utf-8"), r"(?m)^\s+.*\bunzip\b")

    def test_limits(self):
        self.assertEqual((brain_import.MAX_ARCHIVE_BYTES, brain_import.MAX_ENTRIES, brain_import.MAX_TOTAL_BYTES,
                          brain_import.MAX_ENTRY_BYTES, brain_import.MAX_KEPT_ARCHIVES),
                         (50 * 2**20, 2000, 200 * 2**20, 20 * 2**20, 10))

    def test_web_ui_is_wired(self):
        js = ROOT / "web" / "js"
        wizard = (js / "wizard.js").read_text(encoding="utf-8")
        brain = (js / "views" / "brain.js").read_text(encoding="utf-8")
        api = (js / "api.js").read_text(encoding="utf-8")
        self.assertIn("brain_review: reviewBox.checked", wizard)
        self.assertIn("Review brain structure on first start", wizard)
        self.assertIn("checked: true", wizard)
        self.assertIn("accept: BRAIN_ACCEPT", wizard)
        self.assertIn("accept: BRAIN_ACCEPT", brain)
        self.assertIn("'ZIP'", wizard)
        self.assertIn("importZip(program.id, entry.file", wizard)
        self.assertIn(".zip,", brain)
        self.assertIn("MAX_ZIP = 50 * 1024 * 1024", brain)
        self.assertIn("file.size > MAX_ZIP", brain)
        self.assertIn("file.size > MAX_ZIP", wizard)
        self.assertIn("'Review structure'", brain)
        self.assertIn("/brain/review`", brain)
        self.assertIn("tab: 'chat'", brain)
        self.assertIn("Show skipped", brain)
        self.assertIn("timeout: skipped.length ? 0 : null", brain)       # stays until dismissed
        modal = (js / "modal.js").read_text(encoding="utf-8")
        self.assertIn("timeout 0 keeps it until dismissed", modal)
        self.assertIn("method: 'POST', contentType: 'application/zip'", brain)
        self.assertIn("xhr.open(method, path)", api)
        css = (ROOT / "web" / "css" / "tron.css").read_text(encoding="utf-8") + (ROOT / "web" / "css" / "views.css").read_text(encoding="utf-8")
        for cls in (".badge-zip", ".skip-list", ".skip-item"):
            self.assertIn(cls, css)


if __name__ == "__main__":
    unittest.main()
