"""Signed releases: signature, manifest, freshness, download and unpacking (cybertron_common/release.py).

Signatures are made and checked with the real ssh-keygen and throwaway keys. Downloads go to a local HTTPS
server with a throwaway certificate: only the connection is redirected to it, everything above is real.
"""
from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from cybertron_common import release
from release_support import IDENTITY, REPO, SHA, Key, encode, manifest_for, needs_ssh_keygen, pack, tar_gz, write_tree

OPENSSL = shutil.which("openssl")
NOW = datetime(2027, 2, 1, tzinfo=timezone.utc)
TOP = "cybertron-mac-v0.3.0"


class ReleaseTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ct-release-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def refused(self, code, function, *args, **kwargs):
        with self.assertRaises(release.ReleaseError) as caught:
            function(*args, **kwargs)
        text, self.detail = str(caught.exception), caught.exception.detail
        self.assertEqual(caught.exception.code, code, text)
        self.assertNotRegex(text, r"\w(Error|Exception)\b|Errno|status \d")     # the page shows it to everybody
        return text


class VersionTests(ReleaseTestCase):
    def test_versions(self):
        self.assertEqual(release.parse_version("0.2.0"), (0, 2, 0))
        self.assertEqual(release.parse_tag("v10.20.9999"), "10.20.9999")
        self.assertLess(release.parse_version("0.9.0"), release.parse_version("0.10.0"))
        for bad in ("", "1", "1.2", "1.2.3.4", "01.2.3", "1.2.03", "1.2.12345", "1.2.3-rc1", " 1.2.3", "1.2.3\n", "v1.2.3",
                    "1.2.\u0663", "-1.2.3", None, 1):
            with self.subTest(bad):
                self.refused("version", release.parse_version, bad)
        for bad in ("1.2.3", "V1.2.3", "v1.2", "v1.2.3\n", "vv1.2.3", "", None, "v1.2.3/../x"):
            with self.subTest(bad):
                self.refused("version", release.parse_tag, bad)

    def test_what_the_guide_says_about_tags(self):
        """A trial of January 2027 first had the tag v0.2.0-test, and nothing said that this cannot work."""
        guide = (Path(__file__).resolve().parent.parent / "docs" / "RELEASING.md").read_text(encoding="utf-8")
        start = guide.index("A release is called `vX.Y.Z`")
        good, bad = guide[start:guide.index("\n\n", start)].split("Nothing may follow.")
        self.assertEqual([release.parse_tag(tag) for tag in re.findall(r"`(v[\d.]+)`", good)], ["0.2.0"])
        refused = re.findall(r"`(v?\d[^`]*)`", bad)
        self.assertEqual(refused, ["v0.2.0-test", "v0.2.0-rc1", "v0.2", "0.2.0"])
        for tag in refused:
            self.refused("version", release.parse_tag, tag)

    def test_times(self):
        moment = release.parse_time("2027-01-31T23:59:59Z")
        self.assertEqual(moment, datetime(2027, 1, 31, 23, 59, 59, tzinfo=timezone.utc))
        self.assertEqual(release.format_time(moment), "2027-01-31T23:59:59Z")
        for bad in ("2027-02-31T00:00:00Z", "2027-01-31", "2027-01-31T00:00:00", "2027-01-31T00:00:00+00:00",
                    "2027-01-31T00:00:00Z\n", "2027-1-31T00:00:00Z", 1, None):
            with self.subTest(bad):
                self.refused("manifest", release.parse_time, bad)

    def test_identity(self):
        good = {"schema": 1, "repo": REPO, "edition": "mac"}
        self.assertEqual(release.parse_identity(encode(good)), IDENTITY)
        for change in ({"schema": 2}, {"repo": "x"}, {"repo": "a/b/c"}, {"repo": "a/.."}, {"repo": "a/b?c"},
                       {"repo": "https://x/y"}, {"repo": None}, {"edition": "linux"}, {"edition": ""}):
            with self.subTest(change):
                self.refused("manifest", release.parse_identity, encode(dict(good, **change)))


class SignersFileTests(ReleaseTestCase):
    KEY = "AAAAC3NzaC1lZDI1NTE5AAAAI" + "A" * 43     # the form of a key, belongs to nobody

    def test_no_key(self):
        for raw in (b"", b"\n", b"# only a comment\n\n"):
            self.assertEqual(release.parse_signers(raw), ())

    def test_keys_comments_and_line_ends(self):
        line = "release@cybertron ssh-ed25519 %s" % self.KEY
        for text in (line, line + "\n", line + " a comment with words\n", "# x\r\n" + line + "\r\n"):
            with self.subTest(text):
                (signer,) = release.parse_signers(text.encode())
                self.assertEqual(signer.key, self.KEY)
                self.assertRegex(signer.fingerprint, r"\ASHA256:[A-Za-z0-9+/]{43}\Z")

    def test_anything_else_is_refused(self):
        """ssh-keygen accepts far more here than a plain key."""
        good = "release@cybertron ssh-ed25519 %s\n" % self.KEY
        for text in ("* ssh-ed25519 %s\n" % self.KEY, "release@* ssh-ed25519 %s\n" % self.KEY,
                     "release@cybertron,x ssh-ed25519 %s\n" % self.KEY, "someone@else ssh-ed25519 %s\n" % self.KEY,
                     "release@cybertron cert-authority ssh-ed25519 %s\n" % self.KEY,
                     'release@cybertron namespaces="other" ssh-ed25519 %s\n' % self.KEY,
                     "release@cybertron ssh-rsa %s\n" % self.KEY, "ssh-ed25519 %s\n" % self.KEY,
                     "release@cybertron ssh-ed25519\n", "release@cybertron\n", "release@cybertron ssh-ed25519 !!!\n",
                     "release@cybertron ssh-ed25519 %sAAAA\n" % self.KEY, "release@cybertron ssh-ed25519 AAAA\n",
                     good + good, good + "garbage\n", good + "\u00e9\n",
                     # the end of a line for some readers: the key would hide in a comment
                     "# a comment\f" + good, "# a comment\v" + good, "# a comment\r" + good, "# a comment\x1c" + good,
                     good + "\x00\n"):
            with self.subTest(text):
                self.refused("signers", release.parse_signers, text.encode())


@needs_ssh_keygen
class SignatureTests(ReleaseTestCase):
    def setUp(self):
        super().setUp()
        self.key, self.other = Key(self.tmp, "key"), Key(self.tmp, "other")
        self.raw = encode(manifest_for(b"x"))

    def test_fingerprint_is_the_one_ssh_keygen_prints(self):
        shown = subprocess.run([release.SSH_KEYGEN, "-l", "-f", str(self.key.path) + ".pub"], stdout=subprocess.PIPE,
                               check=True, universal_newlines=True).stdout
        self.assertEqual(shown.split()[1], self.key.fingerprint)
        self.assertEqual(release.signature_fingerprint(self.key.sign(self.raw)), self.key.fingerprint)

    def test_one_valid_signature_is_enough(self):
        mine, theirs = self.key.sign(self.raw), self.other.sign(self.raw)
        stale = self.key.sign(b"another manifest")
        for signatures in ([mine], [mine, theirs], [theirs, mine], [stale, mine], [b"damaged", mine]):
            self.assertEqual(release.verify_signature(self.raw, signatures, self.key.signers), self.key.signers[0])

    def test_several_pinned_keys(self):
        """While the key is being changed: installs with the old list, the new list and both."""
        both = self.key.signers + self.other.signers
        self.assertEqual(release.verify_signature(self.raw, [self.other.sign(self.raw)], both), self.other.signers[0])
        self.assertEqual(release.verify_signature(self.raw, [self.key.sign(self.raw)], both), self.key.signers[0])
        signatures = [self.key.sign(self.raw), self.other.sign(self.raw)]
        for pinned in (self.key, self.other):
            self.assertEqual(release.verify_signature(self.raw, signatures, pinned.signers), pinned.signers[0])

    def test_tampered(self):
        signature = self.key.sign(self.raw)
        changed = self.raw.replace(b"0.3.0", b"0.4.0")
        flipped = bytearray(signature)
        flipped[len(signature) // 2] = ord("A") if flipped[len(signature) // 2] != ord("A") else ord("B")
        self.refused("signature", release.verify_signature, changed, [signature], self.key.signers)
        self.refused("signature", release.verify_signature, self.raw + b"\n", [signature], self.key.signers)
        self.refused("signature", release.verify_signature, self.raw, [bytes(flipped)], self.key.signers)
        for bad in (b"", b"x", signature[:-40], signature + b"x", signature * 2, b"\xff" * 100):
            self.refused("signature", release.verify_signature, self.raw, [bad], self.key.signers)
        self.refused("signature", release.verify_signature, self.raw, [], self.key.signers)

    def test_wrong_namespace(self):
        for namespace in ("file", "git", "cybertron-release2"):
            signature = self.key.sign(self.raw, namespace)
            self.refused("signature", release.verify_signature, self.raw, [signature], self.key.signers)

    def test_unknown_key_names_both(self):
        text = self.refused("unknown_key", release.verify_signature, self.raw, [self.other.sign(self.raw)],
                            self.key.signers)
        self.assertIn(self.key.fingerprint, text)
        self.assertIn("claims to be signed with a key that is not installed here (%s)" % self.other.fingerprint, text)

    def test_a_signature_cannot_claim_another_key(self):
        """The key named in the signature only selects which pinned key is checked."""
        signature = self.other.sign(self.raw)
        with mock.patch.object(release, "signature_fingerprint", return_value=self.key.fingerprint):
            self.refused("signature", release.verify_signature, self.raw, [signature], self.key.signers)

    def test_no_key_installed(self):
        self.refused("no_key", release.verify_signature, self.raw, [self.key.sign(self.raw)], ())

    def test_environment_changes_nothing(self):
        fake = self.tmp / "bin" / "ssh-keygen"
        fake.parent.mkdir()
        fake.write_text("#!/bin/sh\nexit 0\n")
        fake.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(fake.parent)}):
            self.refused("signature", release.verify_signature, self.raw, [self.key.sign(b"other")], self.key.signers)

    def test_missing_ssh_keygen_is_never_a_yes(self):
        with mock.patch.object(release, "SSH_KEYGEN", str(self.tmp / "missing")):
            self.refused("no_tool", release.verify_signature, self.raw, [self.key_signature()], self.key.signers)

    def test_a_full_disk_is_never_a_yes(self):
        signature = self.key.sign(self.raw)
        with mock.patch.object(release.tempfile, "TemporaryDirectory", side_effect=OSError(28, "No space left on device")):
            self.refused("no_tool", release.verify_signature, self.raw, [signature], self.key.signers)
        self.assertIn("No space left on device", self.detail)

    def key_signature(self):
        return subprocess.run(["/usr/bin/ssh-keygen", "-Y", "sign", "-f", str(self.key.path), "-n",
                               release.SIGNATURE_NAMESPACE], input=self.raw, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, check=True).stdout

    def test_nothing_is_parsed_before_the_signature_is_valid(self):
        with mock.patch.object(release, "parse_manifest", side_effect=AssertionError("parsed")):
            self.refused("signature", release.open_release, self.raw, [self.key.sign(b"other")], self.key.signers, IDENTITY)

    def test_repository_edition_and_tag(self):
        def opened(tag=None, **changes):
            raw = encode(manifest_for(b"x", **changes))
            return release.open_release(raw, [self.key.sign(raw)], self.key.signers, IDENTITY, tag)

        self.assertEqual(opened("v0.3.0").manifest.version, "0.3.0")
        self.refused("repo", opened, repo="Someone/Cybertron-Mac")
        windows = dict(manifest_for(b"x")["tarball"], name="cybertron-windows-v0.3.0.tar.gz")
        self.refused("edition", opened, edition="windows", tarball=windows)
        self.assertIn("v0.3.0, not v0.2.0", self.refused("tag", opened, "v0.2.0"))


class ManifestTests(ReleaseTestCase):
    def test_all_fields(self):
        manifest = release.parse_manifest(encode(manifest_for(b"x" * 10)))
        self.assertEqual((manifest.repo, manifest.edition, manifest.tag, manifest.version, manifest.commit),
                         (REPO, "mac", "v0.3.0", "0.3.0", SHA))
        self.assertEqual((manifest.tarball_name, manifest.tarball_size), (TOP + ".tar.gz", 10))
        self.assertEqual(manifest.expires_at - manifest.released_at, timedelta(days=180))
        self.assertEqual((manifest.layout, manifest.manual, manifest.launcher_min),
                         (2, False, {"mac": "0.2.0", "windows": "0.2.0"}))
        self.assertEqual(manifest.notes, "What is new\n\n- this\n")

    def test_every_field_is_needed(self):
        for name in manifest_for(b"x"):
            with self.subTest(name):
                data = manifest_for(b"x")
                del data[name]
                self.refused("manifest", release.parse_manifest, encode(data))
        for part in ("tarball", "launcher_min"):
            for name in manifest_for(b"x")[part]:
                with self.subTest("%s.%s" % (part, name)):
                    data = manifest_for(b"x")
                    del data[part][name]
                    self.refused("manifest", release.parse_manifest, encode(data))

    def test_wrong_values(self):
        cases = {
            "schema": [True, "1", 0], "repo": ["x", "a/b/c", 1, "a/b\n"], "edition": ["linux", 1],
            "tag": ["v0.3.1", "0.3.0", "v0.3.0 ", 3], "commit": ["abc", SHA.upper(), SHA + "0", SHA[:-1] + "g"],
            "released_at": ["2027-01-01", "2028-01-01T00:00:00Z", 0], "expires_at": ["never", "2027-01-01T00:00:00Z"],
            "layout": ["2", 0, True, 2.0, -1], "manual": [0, "false", 1, True],       # manual without a reason
            "manual_reason": ["a reason", 1, "x" * 501], "tarball": [[], "x"], "launcher_min": [[], {"mac": "0.2.0"}],
            "min_from": ["0.4.0", "1"], "min_updater": ["0.4.0", "x"],
            "notes": [1, "x" * 20001, "\x1b[31mred", "\x00", "a\rb", "\x85", "\ud800"],
        }
        for name, values in cases.items():
            for value in values:
                with self.subTest(name=name, value=value), self.assertRaises(release.ReleaseError):
                    release.parse_manifest(encode(manifest_for(b"x", **{name: value})))
        for name, values in {"name": ["other.tar.gz", "../%s.tar.gz" % TOP], "size": [0, -1, 1.5, "1", release.MAX_TARBALL + 1],
                             "sha256": ["x", "A" * 64], "unpacked_size": [0, release.MAX_UNPACKED + 1],
                             "entries": [0, release.MAX_ENTRIES + 1, True]}.items():
            for value in values:
                with self.subTest(name=name, value=value), self.assertRaises(release.ReleaseError):
                    data = manifest_for(b"x")
                    data["tarball"][name] = value
                    release.parse_manifest(encode(data))

    def test_strict_json(self):
        good = encode(manifest_for(b"x"))
        for raw in (b"", b"null", b"[]", good[:-1], good + b"x", b"\xff" + good, good.replace(b'"layout": 2', b'"layout": NaN'),
                    good.replace(b'"layout": 2', b'"layout": 2, "layout": 2'), good.replace(b'"layout": 2', b'"layout": 2e0'),
                    b"[" * 100000, good + b" " * release.MAX_MANIFEST):
            with self.subTest(raw[:40]):
                self.refused("manifest", release.parse_manifest, raw)

    def test_a_later_format(self):
        """Another schema is refused. A field this version does not know is not: min_updater is for that."""
        self.refused("schema", release.parse_manifest, encode(manifest_for(b"x", schema=2)))
        self.assertEqual(release.parse_manifest(encode(manifest_for(b"x", later="field"))),
                         release.parse_manifest(encode(manifest_for(b"x"))))

    def test_manual(self):
        manifest = release.parse_manifest(encode(manifest_for(b"x", manual=True, manual_reason="New layout.")))
        self.assertEqual((manifest.manual, manifest.manual_reason), (True, "New layout."))


class FreshnessTests(ReleaseTestCase):
    def manifest(self, **changes):
        return release.parse_manifest(encode(manifest_for(b"x", **changes)))

    def test_fresh(self):
        seen = release.Seen("0.3.0", release.parse_time("2027-01-01T00:00:00Z"))
        for options in ({}, {"seen": seen}, {"installed_released_at": release.parse_time("2026-12-01T00:00:00Z")}):
            self.assertIsNone(release.check_fresh(self.manifest(), clock=NOW, **options))

    def test_expired(self):
        end = release.parse_time("2027-06-30T00:00:00Z")
        release.check_fresh(self.manifest(), clock=end - timedelta(seconds=1))
        self.assertIn("2027-06-30", self.refused("expired", release.check_fresh, self.manifest(), clock=end))

    def test_a_clock_set_back_does_not_revive_an_old_release(self):
        back = release.parse_time("2027-01-02T00:00:00Z")
        later = release.parse_time("2027-07-15T00:00:00Z")
        release.check_fresh(self.manifest(), clock=back)
        self.refused("expired", release.check_fresh, self.manifest(), clock=back, installed_released_at=later)
        self.refused("expired", release.check_fresh, self.manifest(), clock=back, seen=release.Seen("0.3.0", later))

    def test_replayed_older_release(self):
        seen = release.Seen("0.10.0", release.parse_time("2027-01-01T00:00:00Z"))
        text = self.refused("replay", release.check_fresh, self.manifest(), clock=NOW, seen=seen)
        self.assertEqual(text, "GitHub now offers v0.3.0, but this grid has already seen v0.10.0.")

    def test_from_the_future(self):
        released = release.parse_time("2027-01-01T00:00:00Z")
        release.check_fresh(self.manifest(), clock=released - timedelta(hours=48))
        self.assertIn("clock", self.refused("future", release.check_fresh, self.manifest(),
                                            clock=released - timedelta(hours=48, seconds=1)))

    def check(self, installed="0.2.0", updater="0.2.0", layout=2, **changes):
        return release.check_upgrade(self.manifest(**changes), installed=installed, updater=updater, layout=layout)

    def test_upgrade(self):
        self.assertIsNone(self.check())
        self.refused("current", self.check, installed="0.3.0")
        self.refused("older", self.check, installed="0.10.0")
        self.assertIn("New layout.", self.refused("manual", self.check, manual=True, manual_reason="New layout."))
        self.refused("layout", self.check, layout=3)
        self.refused("min_from", self.check, installed="0.1.0")
        self.refused("min_updater", self.check, updater="0.1.9")
        self.refused("version", self.check, installed="unknown")


class ArchiveTests(ReleaseTestCase):
    def manifest(self, tarball, **tarball_fields):
        data = manifest_for(tarball)
        data["tarball"].update(tarball_fields)
        return release.parse_manifest(encode(data))

    def archive_refused(self, tarball, code="archive", **fields):
        outside = {path: path.stat().st_mode for path in self.tmp.rglob("*")}
        target = self.tmp / "out"
        text = self.refused(code, release.extract, io.BytesIO(tarball), self.manifest(tarball, **fields), target)
        self.assertFalse(target.exists(), "something was left behind")
        self.assertEqual({path: path.stat().st_mode for path in self.tmp.rglob("*")}, outside)
        return text

    def test_good_release(self):
        tree = write_tree(self.tmp / "tree")
        tarball = pack(tree, TOP)
        manifest = self.manifest(tarball)
        with open(self.tmp / "file", "wb") as out:
            out.write(tarball)
        with open(self.tmp / "file", "rb") as handle:
            handle.seek(5)                      # wherever the file was left
            code = release.extract(handle, manifest, self.tmp / "out")
        self.assertEqual(code, self.tmp / "out" / TOP)
        self.assertEqual((self.tmp / "out").stat().st_mode & 0o777, 0o700)
        for path in tree.rglob("*"):
            if path.is_file():
                self.assertEqual((code / path.relative_to(tree)).read_bytes(), path.read_bytes())
        release.check_tree(code, manifest)

    def test_tampered_tarball(self):
        tarball = pack(write_tree(self.tmp / "tree"), TOP)
        manifest = self.manifest(tarball)
        for changed in (tarball[:-1], tarball + b"x", tarball[:-1] + bytes([tarball[-1] ^ 1]), b""):
            self.refused("tarball", release.check_tarball, io.BytesIO(changed), manifest)
            # and unpacking does not rely on somebody having checked it
            self.refused("tarball", release.extract, io.BytesIO(changed), manifest, self.tmp / "out")
            self.assertFalse((self.tmp / "out").exists())

    def test_paths_that_leave_the_folder(self):
        good = [(TOP, None), (TOP + "/a", b"a")]
        for name in ("../evil", "/evil", TOP + "/../../evil", TOP + "/../evil", "other/evil", "evil", TOP + "/./evil",
                     TOP + "//evil", TOP + "/a\\..\\evil", TOP + "/line\nbreak", TOP + "/" + "x/" * 600 + "x",
                     TOP + "/" + "x" * 256, TOP + "/" + "\u00e9" * 128, "./" + TOP + "/evil"):
            with self.subTest(name):
                self.assertIn("a path that is not allowed", self.archive_refused(tar_gz([*good, (name, b"evil")])))

    def test_folders_that_are_not_listed(self):
        """tarfile would make them without counting them."""
        for members in ([(TOP + "/a", b"a")], [(TOP, None), (TOP + "/folder/a", b"a")],
                        [(TOP, None), (TOP + "/a", b"a"), (TOP + "/x/y", None)]):
            self.assertIn("a file without its folder", self.archive_refused(tar_gz(members)))

    def test_impossible_numbers(self):
        for size in ("-5", "5"):
            folder = tarfile.TarInfo(TOP)
            folder.type, folder.mode, folder.pax_headers = tarfile.DIRTYPE, 0o755, {"size": size}
            self.assertIn("a size that is not possible", self.archive_refused(tar_gz([(folder, None)]), unpacked_size=1))
        for headers in ({"mtime": "inf"}, {"mtime": "nan"}, {"mtime": "1e300"}):
            with self.subTest(headers):
                member = tarfile.TarInfo(TOP + "/a")
                member.pax_headers = headers
                tarball = tar_gz([(TOP, None), (member, b"a")])
                with contextlib.suppress(release.ReleaseError):             # refused or unpacked, but no other error
                    release.extract(io.BytesIO(tarball), self.manifest(tarball), self.tmp / "out")
                shutil.rmtree(self.tmp / "out", True)

    def test_links_and_devices(self):
        for kind, link in ((tarfile.SYMTYPE, "/etc/passwd"), (tarfile.SYMTYPE, "a"), (tarfile.LNKTYPE, TOP + "/a"),
                           (tarfile.LNKTYPE, "../../etc/passwd"), (tarfile.FIFOTYPE, ""), (tarfile.CHRTYPE, ""),
                           (tarfile.BLKTYPE, ""), (tarfile.CONTTYPE, ""), (b"Z", "")):
            with self.subTest(kind=kind, link=link):
                member = tarfile.TarInfo(TOP + "/evil")
                member.type, member.linkname = kind, link
                text = self.archive_refused(tar_gz([(TOP, None), (TOP + "/a", b"a"), (member, None)]))
                self.assertIn("other than files and folders", text)

    def test_sparse_files(self):
        member = tarfile.TarInfo(TOP + "/evil")
        member.pax_headers = {"GNU.sparse.major": "0", "GNU.sparse.minor": "1", "GNU.sparse.map": "0,1",
                              "GNU.sparse.size": "1000000000"}
        text = self.archive_refused(tar_gz([(TOP, None), (member, b"x")]), unpacked_size=1, entries=2)
        self.assertIn("other than files and folders", text)
        member.pax_headers["GNU.sparse.map"] = "not,numbers"
        self.archive_refused(tar_gz([(TOP, None), (member, b"x")]), unpacked_size=1, entries=2)

    def test_a_path_twice(self):
        self.assertIn("a path twice", self.archive_refused(tar_gz([(TOP, None), (TOP + "/a", b"a"), (TOP + "/a", b"b")])))
        self.archive_refused(tar_gz([(TOP, None), (TOP + "/a", b"a"), (TOP + "/a/b", b"b")]))      # a file used as a folder

    def test_more_or_less_than_stated(self):
        tarball = tar_gz([(TOP, None), (TOP + "/a", b"a" * 1000), (TOP + "/b", b"b" * 1000)])
        for fields in ({"entries": 2}, {"entries": 4}, {"unpacked_size": 1999}, {"unpacked_size": 2001}, {"unpacked_size": 1}):
            with self.subTest(fields):
                self.archive_refused(tarball, **fields)

    def test_a_small_file_that_unpacks_to_a_huge_one(self):
        """Also in a header, which tarfile reads into memory as a whole."""
        member = tarfile.TarInfo(TOP + "/a")
        member.pax_headers = {"comment": "x" * 20_000_000}
        bomb = tar_gz([(TOP, None), (member, b"a")])
        self.assertLess(len(bomb), 100_000)
        self.assertIn("more than the manifest states", self.archive_refused(bomb))

    def test_damaged(self):
        tarball = pack(write_tree(self.tmp / "tree"), TOP)
        for raw in (b"no archive at all", tarball[:200], tarball[:-20], tarball[:60] + b"\x00" * 40 + tarball[100:]):
            with self.subTest(len(raw)):
                self.assertEqual(self.archive_refused(raw, unpacked_size=100000, entries=100),
                                 "The release file is not acceptable: it is damaged.")
                self.assertRegex(self.detail, r"\A\w+: \w")

    def test_rights_in_the_archive_are_not_taken_over(self):
        member = tarfile.TarInfo(TOP + "/a")
        member.mode, member.uid, member.gid = 0o6777, 0, 0
        tarball = tar_gz([(TOP, None), (member, b"a")])
        code = release.extract(io.BytesIO(tarball), self.manifest(tarball), self.tmp / "out")
        self.assertEqual((code / "a").stat().st_mode & 0o7777, 0o755)
        self.assertEqual((code / "a").stat().st_uid, os.getuid())

    def test_an_existing_target_is_never_used(self):
        tarball = pack(write_tree(self.tmp / "tree"), TOP)
        target = self.tmp / "out"
        target.mkdir()
        (target / "mine").write_text("keep")
        with self.assertRaises(FileExistsError):
            release.extract(io.BytesIO(tarball), self.manifest(tarball), target)
        self.assertEqual((target / "mine").read_text(), "keep")

    def test_code_that_is_not_what_the_manifest_says(self):
        for what, change in (("version", {"version": "0.3.1"}), ("edition", {"edition": "windows"}),
                             ("repository", {"repo": "Someone/Else"}), ("layout", {"layout": 3}),
                             ("commit", {"commit": "f" * 40}), ("commit", {"commit": "$Format:%H$"})):
            with self.subTest(change):
                tree = write_tree(self.tmp / "tree", **change)
                text = self.refused("tree", release.check_tree, tree, self.manifest(b"x"))
                self.assertIn(what, text)

    def test_messages_do_not_carry_what_is_in_the_code(self):
        long = "9" * 100_000
        for name, text in ((release.VERSION_FILES[0], '__version__ = "%s"\n' % long), (release.COMMIT_FILE, long),
                           (release.PROVISION_FILE, "LAYOUT_VERSION=%s\n" % long),
                           (release.IDENTITY_FILE, '{"schema": %s.5}' % long), (release.IDENTITY_FILE, '{"schema": 1, "repo": "%s"}' % long)):
            with self.subTest(name):
                tree = write_tree(self.tmp / "tree")
                (tree / name).write_text(text)
                with self.assertRaises(release.ReleaseError) as caught:
                    release.check_tree(tree, self.manifest(b"x"))
                self.assertLess(len(str(caught.exception)), 200)

    def test_incomplete_code(self):
        manifest = self.manifest(b"x")
        for name in release.VERSION_FILES + (release.IDENTITY_FILE, release.PROVISION_FILE, release.COMMIT_FILE):
            with self.subTest(name):
                tree = write_tree(self.tmp / "tree")
                release.check_tree(tree, manifest)
                (tree / name).unlink()
                self.refused("tree", release.check_tree, tree, manifest)
                (tree / name).symlink_to("/etc/hosts")
                self.refused("tree", release.check_tree, tree, manifest)
                (tree / name).unlink()
        tree = write_tree(self.tmp / "tree")
        (tree / "server/cybertron/__init__.py").write_text('__version__ = "0.3.0"\n__version__ = "0.3.0"\n')
        self.refused("tree", release.check_tree, tree, manifest)
        write_tree(tree)
        (tree / "programd/cybertron_programd/__init__.py").write_text('__version__ = "0.2.0"\n')
        self.refused("tree", release.check_tree, tree, manifest)

    def test_this_repository(self):
        """What a real release is made of passes the same checks (apart from the commit, which git fills in)."""
        root = Path(__file__).resolve().parent.parent
        tree = release.describe_tree(release.folder_reader(root))
        self.assertEqual(tree.identity.edition, "mac" if (root / "mac" / "cybertron").exists() else "windows")
        self.assertEqual(tree.identity.repo, {"mac": "MrLazerus/Cybertron-Mac",
                                              "windows": "MrLazerus/Cybertron"}[tree.identity.edition])
        self.assertRegex((root / release.COMMIT_FILE).read_text(), r"\A(\$Format:%H\$|[0-9a-f]{40})\n\Z")


class Server:
    """A local HTTPS server that answers as github.com and as *.githubusercontent.com."""

    def __init__(self, folder: Path):
        self.certificate = folder / "certificate.pem"
        subprocess.run([OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=throwaway",
                        "-addext", "subjectAltName=DNS:github.com,DNS:*.githubusercontent.com",
                        "-keyout", str(folder / "server-key.pem"), "-out", str(self.certificate)],
                       check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(self.certificate, folder / "server-key.pem")
        self.routes: dict = {}
        self.requests: list = []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._answer, args=(connection,), daemon=True).start()

    def _answer(self, connection):
        try:
            with self.context.wrap_socket(connection, server_side=True) as secure:
                secure.settimeout(20)
                head = b""
                while not head.endswith(b"\r\n\r\n"):
                    data = secure.recv(4096)
                    if not data:
                        return
                    head += data
                first, *lines = head.decode().split("\r\n")
                headers = {name.lower(): value.strip() for name, _, value in (line.partition(":") for line in lines if line)}
                url = "https://%s%s" % (headers["host"], first.split()[1])
                self.requests.append((url, headers))
                answer = self.routes.get(url, reply(b"", 404))
                if callable(answer):
                    answer(secure)
                else:
                    secure.sendall(answer)
        except OSError:
            connection.close()

    def close(self):
        self.listener.close()


def reply(body: bytes, status: int = 200, **headers) -> bytes:
    lines = ["HTTP/1.1 %d Status" % status]
    fields = {"content_length": str(len(body))}
    fields.update(headers)
    lines += ["%s: %s" % (name.replace("_", "-"), value) for name, value in fields.items() if value is not None]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


@needs_ssh_keygen
@unittest.skipUnless(OPENSSL, "openssl not available")
class DownloadTests(ReleaseTestCase):
    LATEST = "https://github.com/%s/releases/latest/download/" % REPO
    TAGGED = "https://github.com/%s/releases/download/v0.3.0/" % REPO
    ASSETS = "https://release-assets.githubusercontent.com/"

    @classmethod
    def setUpClass(cls):
        cls.folder = Path(tempfile.mkdtemp(prefix="ct-release-server-"))
        cls.addClassCleanup(shutil.rmtree, cls.folder, True)
        cls.server = Server(cls.folder)
        cls.addClassCleanup(cls.server.close)
        cls.key = Key(cls.folder)
        cls.tarball = pack(write_tree(cls.folder / "tree"), TOP)
        cls.raw = encode(manifest_for(cls.tarball))
        cls.signature = cls.key.sign(cls.raw)
        cls.manifest = release.parse_manifest(cls.raw)

    def setUp(self):
        super().setUp()
        self.server.routes = {
            self.LATEST + "manifest.json": reply(b"", 302, location=self.ASSETS + "1?sig=a%2Fb"),
            self.ASSETS + "1?sig=a%2Fb": reply(self.raw),
            self.LATEST + "manifest.json.sig": reply(self.signature),
            self.TAGGED + TOP + ".tar.gz": reply(b"", 302, location=self.ASSETS + "2"),
            self.ASSETS + "2": reply(self.tarball),
        }
        self.server.requests = []
        for name, value in (("CA_FILE", str(self.server.certificate)), ("_dial", self.dial)):
            patcher = mock.patch.object(release, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def dial(self, host, deadline):
        return socket.create_connection(("127.0.0.1", self.server.port), timeout=5)

    def fetch(self, tag=None):
        return release.fetch_latest(IDENTITY, self.key.signers, tag)

    def limits(self, **values):
        for name, value in values.items():
            patcher = mock.patch.object(release, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_from_github_to_the_code(self):
        found = self.fetch("v0.3.0")
        self.assertEqual((found.raw, found.signatures, found.signer), (self.raw, [self.signature], self.key.signers[0]))
        release.check_fresh(found.manifest, clock=NOW)
        release.check_upgrade(found.manifest, installed="0.2.0", updater="0.2.0", layout=2)
        with open(self.tmp / "tarball", "w+b") as handle:
            release.download_tarball(found.manifest, handle)
            handle.seek(0)
            release.check_tree(release.extract(handle, found.manifest, self.tmp / "out"), found.manifest)
        self.assertEqual([url for url, _ in self.server.requests],
                         [self.LATEST + "manifest.json", self.ASSETS + "1?sig=a%2Fb", self.LATEST + "manifest.json.sig",
                          self.LATEST + "manifest.json.sig2", self.TAGGED + TOP + ".tar.gz", self.ASSETS + "2"])

    def test_what_a_request_says(self):
        self.fetch()
        for _, headers in self.server.requests:
            host = headers.pop("host")
            self.assertRegex(host, r"\A(github\.com|[a-z-]+\.githubusercontent\.com)\Z")
            self.assertEqual(headers, {"user-agent": "Cybertron-Updater", "accept": "*/*", "accept-encoding": "identity",
                                       "connection": "close"})

    def test_environment_changes_nothing(self):
        """No proxy, no other certificates: with any of these in force the download would fail."""
        empty = self.tmp / "none.pem"
        empty.write_text("")
        changed = {name: "http://127.0.0.1:9" for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy")}
        changed.update(SSL_CERT_FILE=str(empty), SSL_CERT_DIR=str(self.tmp), SSLKEYLOGFILE=str(self.tmp / "keys"))
        with mock.patch.dict(os.environ, changed):
            self.assertEqual(self.fetch().manifest.version, "0.3.0")
        self.assertFalse((self.tmp / "keys").exists())

    def test_without_a_key_nothing_is_contacted(self):
        self.limits(_dial=mock.Mock(side_effect=AssertionError("contacted")))
        self.refused("no_key", release.fetch_latest, IDENTITY, ())
        self.refused("version", release.fetch_latest, IDENTITY, self.key.signers, "v1/../../x")

    def test_second_signature(self):
        self.server.routes[self.LATEST + "manifest.json.sig2"] = self.server.routes.pop(self.LATEST + "manifest.json.sig")
        self.assertEqual(self.fetch().signer, self.key.signers[0])

    def test_unsigned_tampered_and_missing(self):
        del self.server.routes[self.LATEST + "manifest.json.sig"]
        self.refused("signature", self.fetch)
        self.server.routes[self.LATEST + "manifest.json.sig"] = reply(self.key.sign(b"other"))
        self.refused("signature", self.fetch)
        self.server.routes[self.LATEST + "manifest.json"] = reply(b"", 404)
        self.refused("none", self.fetch)

    def test_another_release_than_the_one_asked_for(self):
        self.refused("tag", self.fetch, "v0.2.0")

    def test_redirects_that_are_not_followed(self):
        for target in ("http://github.com/x", "http://release-assets.githubusercontent.com/1", "https://example.com/x",
                       "https://github.com.example.com/x", "https://examplegithubusercontent.com/x",
                       "https://githubusercontent.com/x", "https://github.com:8443/x", "https://user@github.com/x",
                       "https://github.com@example.com/x", "https://example.com\\@github.com/x", "//example.com/x",
                       "https://api.github.com/x", "file:///etc/passwd", "ftp://github.com/x", "", "https://[::1]/x",
                       "https://github.com./x"):
            with self.subTest(target):
                self.server.requests = []
                self.server.routes[self.LATEST + "manifest.json"] = reply(b"", 302, location=target)
                self.refused("redirect", self.fetch)
                self.assertEqual(len(self.server.requests), 1)
        self.server.routes[self.LATEST + "manifest.json"] = reply(b"", 302)     # no target at all
        self.refused("redirect", self.fetch)

    def test_number_of_redirects(self):
        def chain(length):
            urls = [self.LATEST + "manifest.json"] + ["https://github.com/hop/%d" % n for n in range(length)]
            for here, there in zip(urls, urls[1:]):
                self.server.routes[here] = reply(b"", 301, location=there.replace("https://github.com", ""))     # relative
            self.server.routes[urls[-1]] = reply(self.raw)

        chain(5)
        self.assertEqual(self.fetch().manifest.tag, "v0.3.0")
        chain(6)
        self.refused("redirect", self.fetch)

    def test_certificates(self):
        # the certificate covers one level below githubusercontent.com
        self.server.routes[self.LATEST + "manifest.json"] = reply(b"", 302, location="https://a.b.githubusercontent.com/1")
        self.refused("certificate", self.fetch)
        other = Path(tempfile.mkdtemp(dir=self.tmp))
        stranger = Server(other)
        self.addCleanup(stranger.close)
        self.limits(CA_FILE=str(stranger.certificate))
        text = self.refused("certificate", self.fetch)
        self.assertTrue(text.startswith("The certificate of the update server could not be confirmed. Something in this network"), text)
        self.assertIn("CERTIFICATE_VERIFY_FAILED", self.detail)
        for code in (9, 10):        # not valid yet, and expired: then it can be the clock
            expired = ssl.SSLCertVerificationError(1, "not valid now")
            expired.verify_code = code
            self.limits(_connect=mock.Mock(side_effect=expired))
            self.assertEqual(self.refused("certificate", self.fetch),
                             "The certificate of the update server could not be confirmed. Check the clock of the grid machine.")

    def test_no_certificates_on_this_machine(self):
        """Then nothing is downloaded. OpenSSL's variables do not name others."""
        good, requests = release.CA_FILE, len(self.server.requests)
        damaged = self.tmp / "damaged"
        damaged.write_text("not a certificate\n")
        with mock.patch.dict(os.environ, {"SSL_CERT_FILE": good, "SSL_CERT_DIR": str(self.tmp)}):
            for path in (self.tmp / "missing", damaged):
                self.limits(CA_FILE=str(path))
                self.assertIn("ca-certificates", self.refused("certificate", self.fetch))
        self.assertEqual(len(self.server.requests), requests)

    def test_too_large(self):
        for name, limit in (("manifest.json", release.MAX_MANIFEST), ("manifest.json.sig", release.MAX_SIGNATURE)):
            whole = self.server.routes[self.LATEST + name]
            # what Content-Length says, and what really arrives when it says nothing
            for answer in (reply(b"x", content_length=str(limit + 1)), reply(b"x" * (limit + 1), content_length=None)):
                self.server.routes[self.LATEST + name] = answer
                self.refused("too_large", self.fetch)
            self.server.routes[self.LATEST + name] = whole
        self.server.routes[self.ASSETS + "2"] = reply(self.tarball + b"x", content_length=None)
        self.refused("too_large", release.download_tarball, self.manifest, io.BytesIO())

    def test_other_tarball(self):
        for answer in (reply(self.tarball[:-1]), reply(self.tarball[:-1] + b"x"), reply(b"")):
            self.server.routes[self.ASSETS + "2"] = answer
            self.refused("tarball", release.download_tarball, self.manifest, io.BytesIO())

    def test_broken_answers(self):
        for answer, detail in ((reply(b"", 500), "answered with status 500"), (reply(b"", 403), "answered with status 403"),
                               (reply(self.raw[:50], content_length=str(len(self.raw))), "bytes were still to come"),
                               (b"", "RemoteDisconnected|Error"), (b"garbage\r\n\r\n", "BadStatusLine"),
                               (reply(self.raw, content_encoding="gzip"), "Content-Encoding"),
                               (reply(b"zz\r\n", content_length=None, transfer_encoding="chunked"), r"^\w+")):
            with self.subTest(answer[:60]):
                self.server.routes[self.ASSETS + "1?sig=a%2Fb"] = answer
                text = self.refused("network", self.fetch)
                self.assertRegex(text, r"\AThe (connection to the )?update server .*(Check the internet connection and try again|Try "
                                       r"again later)\.\Z")
                self.assertRegex(self.detail, detail)

    def test_no_connection(self):
        """In words for everybody. What the system calls it is for the log."""
        for problem, detail in ((ConnectionRefusedError(111, "Connection refused"), "ConnectionRefusedError: [Errno 111] Connection refused"),
                                (socket.gaierror(-3, "Temporary failure in name resolution"),
                                 "gaierror: [Errno -3] Temporary failure in name resolution"),
                                (ConnectionResetError(), "ConnectionResetError"),
                                (OSError(0, "one\nFAKE line of the log\x1b[2J"), "OSError: [Errno 0] one FAKE line of the log [2J")):
            with self.subTest(detail):
                self.limits(_dial=mock.Mock(side_effect=problem))
                self.assertEqual(self.refused("network", self.fetch),
                                 "The update server could not be reached. Check the internet connection and try again.")
                self.assertEqual(self.detail, detail)

    def slowly(self, parts, pause):
        def answer(secure):
            for part in parts:
                secure.sendall(part)
                time.sleep(pause)
        return answer

    def timed(self, function, *args):
        started = time.monotonic()
        text = self.refused("timeout", function, *args)
        return time.monotonic() - started, text

    def test_a_server_that_sends_one_byte_at_a_time(self):
        """Each byte would start an ordinary timeout again, in the headers as well as in the content."""
        self.limits(SMALL_SECONDS=1)
        whole = reply(self.raw)
        end = whole.index(b"\r\n\r\n") + 4
        for answer in (self.slowly([whole[i:i + 1] for i in range(len(whole))], 0.1),
                       self.slowly([whole[:end]] + [whole[i:i + 1] for i in range(end, len(whole))], 0.1)):
            self.server.routes[self.ASSETS + "1?sig=a%2Fb"] = answer
            seconds, _ = self.timed(self.fetch)
            self.assertLess(seconds, 5)

    def test_no_answer(self):
        self.limits(SMALL_SECONDS=0.5)
        self.server.routes[self.ASSETS + "1?sig=a%2Fb"] = self.slowly([b""], 3)
        seconds, text = self.timed(self.fetch)
        self.assertLess(seconds, 2.5)
        self.assertEqual(text, "The update server did not answer in time. Check the internet connection and try again.")
        self.assertIn("TimeoutError", self.detail)

    def test_no_tls_handshake(self):
        self.limits(CONNECT_SECONDS=0.5)
        silent = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(silent.close)
        self.limits(_dial=lambda host, deadline: socket.create_connection(silent.getsockname()))
        seconds, _ = self.timed(self.fetch)
        self.assertLess(seconds, 2.5)

    def test_slow_tarball(self):
        self.limits(SLOW_SECONDS=0.5)
        head = reply(self.tarball)[:-len(self.tarball)]
        self.server.routes[self.ASSETS + "2"] = self.slowly([head] + [self.tarball[i:i + 10] for i in range(0, 2000, 10)], 0.05)
        seconds, text = self.timed(release.download_tarball, self.manifest, io.BytesIO())
        self.assertIn("too slow", text)
        self.assertLess(seconds, 5)
        self.server.routes[self.ASSETS + "2"] = self.slowly([head + self.tarball[:100]], 3)        # nothing more at all
        seconds, _ = self.timed(release.download_tarball, self.manifest, io.BytesIO())
        self.assertLess(seconds, 2.5)

    def test_an_error_of_the_target_is_not_taken_for_one_of_the_network(self):
        full = mock.Mock()
        full.write.side_effect = OSError(28, "No space left on device")
        with self.assertRaises(OSError) as caught:
            release.download_tarball(self.manifest, full)
        self.assertEqual(caught.exception.errno, 28)

    def test_real_addresses(self):
        """_dial itself, which the other tests replace: port 443 of the host, and the limit for each address."""
        mock.patch.stopall()
        calls = []

        class Connection:
            def __init__(self, *kind):
                calls.append(kind)

            def settimeout(self, seconds):
                calls.append(seconds)

            def connect(self, address):
                calls.append(address)
                if address[0] == "first":
                    raise TimeoutError

            def close(self):
                calls.append("closed")

        found = [(1, 2, 3, "", ("first", 443)), (4, 5, 6, "", ("second", 443))]
        with mock.patch.object(release.socket, "getaddrinfo", return_value=found) as lookup, \
                mock.patch.object(release.socket, "socket", Connection):
            self.assertIsInstance(release._dial("github.com", time.monotonic() + 30), Connection)
            lookup.assert_called_once_with("github.com", 443, type=socket.SOCK_STREAM)
            self.assertEqual(calls, [(1, 2, 3), 10, ("first", 443), "closed", (4, 5, 6), 10, ("second", 443)])
            with self.assertRaises(TimeoutError):
                release._dial("github.com", time.monotonic() - 1)


class ModuleTests(unittest.TestCase):
    def test_can_be_copied_on_its_own(self):
        """The updater keeps a copy of this one file: nothing from Cybertron, nothing from outside the library."""
        source = Path(release.__file__).read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                self.assertFalse(getattr(node, "level", 0), ast.unparse(node))
                for name in [node.module] if isinstance(node, ast.ImportFrom) else [alias.name for alias in node.names]:
                    self.assertIn(name.split(".")[0], sys.stdlib_module_names)
        self.assertNotIn("environ", source.split('"""', 2)[2])      # no variable changes what it accepts

    def test_limits_of_the_design(self):
        self.assertEqual((release.MAX_MANIFEST, release.MAX_SIGNATURE, release.MAX_TARBALL), (262144, 4096, 104857600))
        self.assertEqual((release.CONNECT_SECONDS, release.SMALL_SECONDS, release.TARBALL_SECONDS), (10, 30, 900))
        self.assertEqual((release.SLOW_SECONDS, release.SLOW_BYTES_PER_SECOND, release.MAX_REDIRECTS), (60, 10240, 5))
        self.assertEqual((release.MAX_AHEAD, release.MAX_NOTES), (timedelta(hours=48), 20000))


class DocumentationTests(ReleaseTestCase):
    ROOT = Path(__file__).resolve().parent.parent

    def test_the_manifest_in_the_specification(self):
        text = (self.ROOT / "SPEC.md").read_text(encoding="utf-8")
        text = text[text.index("\n## 11. Signed releases"):text.index("\n## Deviations")]
        example = re.search(r"```json\n(.*?)```", text, re.S).group(1)
        raw = example.replace("<40 hex>", SHA).replace("<64 hex>", "0" * 64).encode()
        manifest = release.parse_manifest(raw)
        release.check_identity(manifest, release.parse_identity((self.ROOT / release.IDENTITY_FILE).read_bytes()))
        self.assertEqual(set(json.loads(raw)), set(manifest_for(b"")))
        self.assertEqual(manifest.expires_at - manifest.released_at, timedelta(days=180))

    @needs_ssh_keygen
    @unittest.skipUnless(shutil.which("bash"), "bash not available")
    def test_the_command_for_checking_a_release_by_hand(self):
        readme = (self.ROOT / "README.md").read_text(encoding="utf-8")
        command = re.search(r"ssh-keygen -Y verify .*?< manifest\.json\n", readme, re.S).group(0)
        self.assertIn("<folder>/vm/release-signers", command)
        key, other = Key(self.tmp, "key"), Key(self.tmp, "other")
        (self.tmp / "vm").mkdir()
        # with the comment of the real file, which ssh-keygen has to skip as well
        comments = [line for line in (self.ROOT / release.SIGNERS_FILE).read_text().splitlines() if line.startswith("#")]
        (self.tmp / "vm" / "release-signers").write_text("\n".join(comments + [key.line]))
        (self.tmp / "manifest.json").write_bytes(b"{}\n")
        for signer, good in ((key, True), (other, False)):
            (self.tmp / "manifest.json.sig").write_bytes(signer.sign(b"{}\n"))
            done = subprocess.run(["bash", "-c", command.replace("<folder>", ".")], cwd=str(self.tmp),
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
            self.assertEqual(done.returncode == 0, good, done.stdout)
            self.assertEqual('Good "cybertron-release" signature' in done.stdout, good, done.stdout)
            self.assertEqual(key.fingerprint in done.stdout, good, done.stdout)


if __name__ == "__main__":
    unittest.main()
