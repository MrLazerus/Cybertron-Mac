"""The files for the computer outside the programs' machine: from a tag to the place where they run.

A made-up release with this repository's own files is made by scripts/make_release.py, signed with throwaway keys and
unpacked with the code of an installation. On a Mac the real launcher then takes the bundle out of it.
"""
from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tarfile
import unittest
from pathlib import Path
from unittest import mock

import make_release
from cybertron_common import release
from release_support import Key
from test_make_release import LIMITS, MakeReleaseTestCase, git

try:
    from test_mac_gpu import IS_MAC, MacRig, sha, tar_of
except ImportError:                     # the other repository has no Mac part
    IS_MAC, MacRig = False, object

REPO = Path(__file__).resolve().parent.parent
BUNDLE, SIG, SIG2 = "host-bundle.tar", "host-bundle.tar.sig", "host-bundle.tar.sig2"
MAC_FILES = ("cybertron", "cybertron.icns", "lima.yaml.in", "register-provider.py", "gpu-install.json", "gpu-models.json",
             "local-llm-models.json")


def contents(bundle: bytes) -> list[tuple[str, bytes]]:
    with tarfile.open(fileobj=io.BytesIO(bundle)) as archive:
        return [(member.name, archive.extractfile(member).read()) for member in archive.getmembers()]


class HostCase(MakeReleaseTestCase):
    def setUp(self):
        super().setUp()
        for name in ("hostgpu", "common"):
            shutil.copytree(REPO / name, self.repo / name, ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"))
        self.put("windows/Start-Cybertron.ps1", "# start\r\n")
        for name in ("Cybertron-Gpu.ps1", "gpu-distro.sh", "gpu-install.json", "gpu-models.json"):
            self.put("windows/" + name, (REPO / "windows" / name).read_bytes())
        self.put("windows/README.md", "x\n")
        for name in (*MAC_FILES, "README.md", "make-icon.sh"):
            source = REPO / "mac" / name
            self.put("mac/" + name, source.read_bytes() if source.exists() else "#\n")

    def put(self, name: str, content: str | bytes) -> None:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())

    def sign_host(self, key: Key | None = None, name: str = SIG, namespace: str = "cybertron-host-bundle") -> None:
        (self.dist / name).write_bytes((key or self.key).sign((self.dist / BUNDLE).read_bytes(), namespace))

    def first_round(self, version: str = "0.2.0", **tree) -> bytes:
        shutil.rmtree(self.dist, True)
        self.commit_release(version, **tree)
        self.assertIsNone(self.build("v" + version))
        self.assertEqual([path.name for path in self.dist.iterdir()], [BUNDLE])
        return (self.dist / BUNDLE).read_bytes()

    def installed(self, version: str = "0.2.0", key: Key | None = None, second: Key | None = None, **tree) -> Path:
        """/opt/cybertron after an upgrade to a release that was made, signed and checked as docs/RELEASING.md says."""
        self.first_round(version, **tree)
        self.sign_host(key)
        if second:
            self.sign_host(second, SIG2)
        manifest = self.build("v" + version)
        self.sign(key)
        if second:
            self.sign(second, "manifest.json.sig2")
        self.verify()
        with open(self.dist / manifest.tarball_name, "rb") as tarball:
            code = release.extract(tarball, manifest, self.tmp / ("code-" + version))
        release.check_tree(code, manifest)
        return code


class MakeTests(HostCase):
    def test_two_rounds(self):
        bundle = self.first_round()
        self.sign_host()
        manifest = self.build("v0.2.0")
        self.assertEqual(sorted(path.name for path in self.dist.iterdir()), ["cybertron-mac-v0.2.0.tar.gz", "manifest.json"])
        self.sign()
        self.verify()
        self.assertIn("%s: signed with %s" % (BUNDLE, self.key.fingerprint), self.said)
        with tarfile.open(self.dist / manifest.tarball_name) as archive:
            top = "cybertron-mac-v0.2.0/hostgpu/"
            self.assertEqual(archive.extractfile(top + BUNDLE).read(), bundle)
            other, added = archive.getmember(top + "cybertron_hostgpu/service.py"), archive.getmember(top + SIG)
            for what in ("mode", "mtime", "uid", "gid", "uname", "gname", "type"):
                self.assertEqual(getattr(added, what), getattr(other, what), what)
        # the same tag gives the same bytes, each time
        tarball = (self.dist / manifest.tarball_name).read_bytes()
        shutil.rmtree(self.dist)
        self.assertIsNone(self.build("v0.2.0"))
        self.assertEqual((self.dist / BUNDLE).read_bytes(), bundle)
        self.sign_host()
        self.assertEqual(self.build("v0.2.0"), manifest)
        self.assertEqual((self.dist / manifest.tarball_name).read_bytes(), tarball)

    def test_what_is_in_it(self):
        bundle = self.first_round()
        files = dict(contents(bundle))
        self.assertEqual(files["VERSION"], b"0.2.0\n")
        own = {"hostgpu/" + str(path.relative_to(self.repo / "hostgpu")) for pattern in ("*.py", "backends/*.py", "*.sb.in")
               for path in (self.repo / "hostgpu/cybertron_hostgpu").glob(pattern)}
        self.assertEqual(set(files), {"VERSION", "release-signers", "hostgpu/cybertron_common/__init__.py",
                                      "hostgpu/cybertron_common/hostgpu.py", *MAC_FILES, *own})
        with tarfile.open(fileobj=io.BytesIO(bundle)) as archive:
            members = archive.getmembers()
        self.assertEqual([member.name for member in members], sorted(files))
        self.assertEqual({(member.type, member.mtime, member.uid) for member in members}, {(tarfile.REGTYPE, 0, 0)})
        self.assertEqual({member.name for member in members if member.mode != 0o644}, {"cybertron"})

    def test_it_needs_nothing_that_is_not_in_it(self):
        """Every module can be imported from these files alone."""
        folder = self.tmp / "alone"
        for name, content in contents(self.first_round()):
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(content)
        modules = [".".join(path.relative_to(folder / "hostgpu").with_suffix("").parts)
                   for path in sorted((folder / "hostgpu/cybertron_hostgpu").rglob("*.py")) if path.stem != "__main__"]
        code = "import sys, importlib; sys.path.insert(0, sys.argv[1]); [importlib.import_module(m) for m in sys.argv[2:]]"
        done = subprocess.run([sys.executable, "-I", "-c", code, str(folder / "hostgpu"), *modules], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_windows(self):
        self.put("hostgpu/cybertron_hostgpu/setup.sh", "#\n")
        files = dict(contents(self.first_round(edition="windows")))
        self.assertLessEqual({"VERSION", "release-signers", "Start-Cybertron.ps1", "Cybertron-Gpu.ps1", "gpu-distro.sh", "gpu-install.json",
                              "hostgpu/cybertron_hostgpu/setup.sh", "hostgpu/cybertron_hostgpu/service.py"}, set(files))
        self.assertFalse({"cybertron", "README.md", "hostgpu/cybertron_hostgpu/job.sb.in"} & set(files))
        # and a file of the other edition is no reason to stop here
        self.assertNotIn("hostgpu/cybertron_hostgpu/setup.sh", dict(contents(self.first_round("0.3.0"))))

    def test_names_that_nobody_decided_about(self):
        for number, name in enumerate(("hostgpu/cybertron_hostgpu/notes.txt", "hostgpu/other/x.py", "mac/new-tool",
                                       "hostgpu/cybertron_hostgpu/backends/more/x.py", "hostgpu/" + BUNDLE + ".old"), 1):
            with self.subTest(name):
                self.put(name, "x\n")
                self.commit_release("0.2.%d" % number)
                self.stopped("is not a file that the computer may get", self.build, "v0.2.%d" % number)
                self.assertFalse(self.dist.exists())
                git(self.repo, "rm", "-q", name)
        git(self.repo, "rm", "-q", "mac/gpu-models.json")
        self.commit_release("0.3.0")
        self.stopped("are missing: gpu-models.json", self.build, "v0.3.0")

    def test_what_is_signed_has_to_be_right(self):
        bundle = self.first_round()
        self.sign_host(Key(self.tmp, "stranger"))
        self.stopped("not signed with a key in vm/release-signers", self.build, "v0.2.0")
        self.sign_host(namespace="cybertron-release")
        self.stopped("not signed with a key", self.build, "v0.2.0")
        (self.dist / SIG).write_bytes(b"something")
        self.stopped("is not a signature", self.build, "v0.2.0")
        (self.dist / BUNDLE).write_bytes(bundle + b"\0" * 512)
        self.sign_host()
        self.stopped("not the one that belongs to this release", self.build, "v0.2.0")
        (self.dist / BUNDLE).unlink()
        self.stopped("not the one that belongs to this release", self.build, "v0.2.0")
        self.assertFalse((self.dist / "manifest.json").exists())

    def test_a_release_without_them_is_noticed(self):
        self.commit_release("0.2.0")
        with mock.patch.object(make_release, "host_bundle", return_value=None):
            self.build("v0.2.0")
        self.sign()
        self.stopped("files for the computer .* are missing", self.verify)

    def test_a_change_of_keys(self):
        new = Key(self.tmp, "new")
        self.installed("0.2.0")
        self.installed("0.3.0", second=new, signers=self.key.line + new.line)
        self.assertFalse([line for line in self.said if "WARNING" in line])
        # only the new one: computers that skipped 0.3.0 cannot check it
        self.installed("0.4.0", key=new, signers=new.line)
        self.assertTrue([line for line in self.said if "computers with the files of v0.2.0 do not know" in line], self.said)
        # a stolen key: the old signature for what is installed, the new one for the list in the release
        self.installed("0.5.0", second=new, signers=new.line)
        self.assertFalse([line for line in self.said if "WARNING" in line])

    def test_what_the_command_says(self):
        self.commit_release("0.2.0", limits=LIMITS)
        out = io.StringIO()
        with mock.patch.object(make_release, "REPO", self.repo), mock.patch("sys.stdout", out):
            self.assertEqual(make_release.main(["v0.2.0", "--manual", "by hand", "--dist", str(self.dist)]), 0)
        self.assertIn("ssh-keygen -Y sign -f <key> -n cybertron-host-bundle ", out.getvalue())
        self.assertIn("make_release.py v0.2.0 --manual 'by hand' --dist", out.getvalue())


@unittest.skipUnless(IS_MAC and (REPO / "mac").is_dir(), "the macOS launcher")
class MacTests(HostCase):
    """The real launcher takes what such a release brings."""

    def setUp(self):
        super().setUp()
        self.mac = MacRig()
        self.mac.setUp()
        self.addCleanup(self.mac.doCleanups)
        self.home = self.mac.home
        self.keys_there = self.home / "share" / "release-signers"
        self.keys_there.write_text(self.key.line)
        for name in ("lima.yaml.in", "local-llm-models.json"):
            (self.home / "share" / name).write_text("old\n")

    def serve(self, bundle: bytes, signature: bytes) -> str:
        """As gridctl gpu-host-bundle hands over the two files in /opt/cybertron/hostgpu. Gives back the digest."""
        (self.mac.vm / "bundle.tar").write_bytes(tar_of([(BUNDLE, bundle), (SIG, signature)]))
        return sha(bundle)

    def serve_release(self, version: str = "0.4.0", **options) -> str:
        folder = self.installed(version, **options) / "hostgpu"
        return self.serve((folder / BUNDLE).read_bytes(), (folder / SIG).read_bytes())

    def update(self, digest: str, before: str = ""):
        return self.mac.source('%s GPU_WHO=page; gpu_work host-update %s' % (before, digest))

    def snapshot(self) -> dict:
        return {str(path.relative_to(self.home)): (path.read_bytes(), path.stat().st_mode) for path in self.home.rglob("*")
                if path.is_file() and self.mac.gpu not in path.parents and ".host-update-new." not in str(path)}

    def check_new(self, version: str = "0.4.0") -> None:
        share = self.home / "share"
        self.assertEqual((self.home / "bin/cybertron").read_bytes(), (REPO / "mac/cybertron").read_bytes())
        self.assertTrue(os.access(self.home / "bin/cybertron", os.X_OK))
        for name in MAC_FILES[1:]:
            self.assertEqual((share / name).read_bytes(), (REPO / "mac" / name).read_bytes(), name)
        for name in ("cybertron_hostgpu/service.py", "cybertron_hostgpu/backends/mac_mlx.py", "cybertron_hostgpu/job.sb.in"):
            self.assertEqual((share / "hostgpu" / name).read_bytes(), (REPO / "hostgpu" / name).read_bytes(), name)
        self.assertIn("VERSION=%s\n" % version, (self.home / "config").read_text())
        self.assertEqual([path.name for path in self.home.glob(".host-update*")], [])

    def test_from_the_release_to_the_mac(self):
        (self.home / "bin/cybertron").write_text((self.home / "bin/cybertron").read_text() + "# an older one\n")
        proc = self.update(self.serve_release())
        self.assertEqual((proc.returncode, self.mac.last()), (0, ("done", "")), proc.stderr)
        self.check_new()

    def test_refused(self):
        digest = self.serve_release()
        raw = dict(contents((self.mac.vm / "bundle.tar").read_bytes()))
        good, files = raw[BUNDLE], contents(raw[BUNDLE])
        link = tarfile.TarInfo("hostgpu/cybertron_hostgpu/more.py")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        older = [(name, b"0.2.9\n" if name == "VERSION" else content) for name, content in files]
        cases = {"an older version": older, "an extra file": [*files, ("notes.txt", b"x")], "a link": [*files, (link, b"")],
                 "a path upwards": [*files, ("hostgpu/../../evil.py", b"x")],
                 "a missing file": [one for one in files if one[0] != "gpu-models.json"]}
        before = self.snapshot()
        for name, entries in cases.items():
            with self.subTest(name):
                made = tar_of(entries)
                self.assertEqual(self.update(self.serve(made, self.key.sign(made, "cybertron-host-bundle"))).returncode, 1)
                self.assertEqual((self.mac.last(), self.snapshot()), (("failed", "signature"), before))
        changed = bytearray(good)
        changed[len(changed) // 2] ^= 1
        for name, made, signature in (("a wrong key", good, Key(self.tmp, "other").sign(good, "cybertron-host-bundle")),
                                      ("a changed byte", bytes(changed), raw[SIG]), ("no signature", good, b"")):
            with self.subTest(name):
                self.assertEqual(self.update(self.serve(made, signature)).returncode, 1)
                self.assertEqual((self.mac.last(), self.snapshot()), (("failed", "signature"), before))
        self.serve(good, raw[SIG])
        self.assertEqual(self.update(digest).returncode, 0)

    def test_a_crash_before_it_is_decided_changes_nothing(self):
        digest, before = self.serve_release(), self.snapshot()
        proc = self.update(digest, "sync() { kill -KILL $$; };")
        self.assertEqual((proc.returncode, self.snapshot()), (-9, before))
        self.assertTrue(list(self.home.glob(".host-update-new.*")))
        self.mac.helper()                   # the next start clears up, and the same upgrade works then
        self.mac.until(lambda: self.mac.said("beside").get("nonce"), what="the first round")
        self.assertEqual((list(self.home.glob(".host-update*")), self.snapshot()), ([], before))
        self.mac.request("host-update", digest)
        self.mac.until(lambda: self.mac.said("offer").get("host_version") == "0.4.0", what="the new offer")
        self.check_new()

    def test_a_crash_after_that_is_finished_by_the_next_start(self):
        proc = self.update(self.serve_release(), "gpu_replace_code() { kill -KILL $$; };")
        self.assertEqual(proc.returncode, -9)
        self.assertTrue((self.home / ".host-update").is_dir())
        self.mac.helper()
        self.mac.until(lambda: self.mac.said("beside").get("nonce"), what="the first round")
        self.check_new()

    def test_keys_change_as_in_the_vm(self):
        new = Key(self.tmp, "new")
        digest = self.serve_release("0.4.0", signers=self.key.line + new.line)
        self.assertEqual(self.update(digest).returncode, 0)
        self.assertEqual(self.keys_there.read_text(), self.key.line + new.line)
        # the next one is by the new key alone
        self.assertEqual(self.update(self.serve_release("0.5.0", key=new, signers=new.line)).returncode, 0)
        self.assertEqual(self.keys_there.read_text(), new.line)
        # two signatures: one for the list that is installed, one for the list that comes
        third = Key(self.tmp, "third")
        self.assertEqual(self.update(self.serve_release("0.6.0", key=new, second=third, signers=third.line)).returncode, 0)
        self.assertEqual(self.keys_there.read_text(), third.line)

    def test_a_list_of_keys_that_is_not_taken(self):
        files = contents(self.first_round("0.4.0"))
        other = Key(self.tmp, "other").line
        before = self.snapshot()
        for name, text in (("without the key of this release", other), ("empty", "# none\n"),
                           ("everybody", self.key.line + "* " + other.split(" ", 1)[1]),
                           ("an authority", self.key.line + other.replace(" ", " cert-authority ", 1)),
                           ("twice", self.key.line * 2), ("hidden", self.key.line + "# x\x0b" + other)):
            with self.subTest(name):
                made = tar_of([(file, text.encode() if file == "release-signers" else content) for file, content in files])
                self.assertEqual(self.update(self.serve(made, self.key.sign(made, "cybertron-host-bundle"))).returncode, 1)
                self.assertEqual(self.snapshot(), before)
                with self.assertRaises(release.ReleaseError):       # the VM would not take it either
                    release.verify_signature(made, [self.key.sign(made)], release.parse_signers(text.encode()))

    def test_by_hand_the_installed_keys_stay(self):
        other = Key(self.tmp, "other").line
        self.put("vm/release-signers", other)
        install = 'REPO="%s"; %%s install_release_keys' % self.repo
        proc = self.mac.source(install % "")
        self.assertEqual((proc.returncode, self.keys_there.read_text()), (0, self.key.line))
        self.assertIn("The installed ones stay", proc.stderr)
        self.assertEqual(self.mac.source(install % "REPLACE_KEY=SHA256:x;").returncode, 0)
        self.assertEqual(self.keys_there.read_text(), other)
        for text in ("", "damaged\n"):      # none that could be used: as in the VM, those of the folder
            self.keys_there.write_text(text)
            self.assertEqual(self.mac.source(install % "").stderr, "")
            self.assertEqual(self.keys_there.read_text(), other)
        proc = self.mac.run_cli("upgrade", "--replace-release-key", "x")
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
