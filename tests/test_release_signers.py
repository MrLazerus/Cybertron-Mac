"""The keys in vm/release-signers, which decide what every installation accepts as a release.

A change of that file needs the same change in FINGERPRINTS below, confirmed by the owner of the key. So a
test key, or a key slipped into another change, cannot get in unnoticed. No private key may be in the
repository, not even one of a test.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from cybertron_common import release

REPO = Path(__file__).resolve().parent.parent
GIT = shutil.which("git")

FINGERPRINTS = ["SHA256:XEpSLUmPj7NugY0r8onCKLl6u4ws/bpmcYMkWCnWupg"]

PRIVATE_KEY_RE = re.compile(
    rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    rb"|b3BlbnNzaC1rZXktdjE[A-Za-z0-9+/]"           # the start of every OpenSSH private key, in base64
    rb"|PuTTY-User-Key-File-[0-9]")


def repository_files() -> list[Path]:
    """Tracked files and new ones that git does not ignore. All files when this is no git checkout, or git
    does not want to read it (it belongs to somebody else, as in a container)."""
    names = None
    if GIT and (REPO / ".git").exists():
        done = subprocess.run([GIT, "-C", str(REPO), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        names = done.stdout.split(b"\0") if done.returncode == 0 else None
    if names is not None:
        paths = [REPO / name.decode("utf-8", "surrogateescape") for name in names if name]
    else:
        skipped = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", "node_modules", "dist"}
        paths = [path for path in REPO.rglob("*") if not skipped.intersection(path.relative_to(REPO).parts)]
    return [path for path in paths if path.is_file() and not path.is_symlink()]


class SignersTests(unittest.TestCase):
    def test_exactly_the_confirmed_keys(self):
        raw = (REPO / release.SIGNERS_FILE).read_bytes()
        self.assertEqual([signer.fingerprint for signer in release.parse_signers(raw)], FINGERPRINTS)

    def test_ssh_keygen_sees_the_same_keys(self):
        """In case our reading of the file and that of ssh-keygen differ."""
        if not Path(release.SSH_KEYGEN).exists():
            self.skipTest("ssh-keygen not available")
        lines = (REPO / release.SIGNERS_FILE).read_text().splitlines()
        keys = "".join(line.split(None, 1)[1] + "\n" for line in lines if line and not line.startswith("#"))
        shown = subprocess.run([release.SSH_KEYGEN, "-l", "-f", "-"], input=keys, stdout=subprocess.PIPE, check=True,
                               universal_newlines=True).stdout
        self.assertEqual([line.split()[1] for line in shown.splitlines()], FINGERPRINTS)

    def test_fingerprints_are_published(self):
        """README.md names them for comparison with the installed file."""
        text = (REPO / "README.md").read_text(encoding="utf-8")
        self.assertEqual([value for value in FINGERPRINTS if value not in text], [])

    def test_no_private_key_in_the_repository(self):
        files = repository_files()
        self.assertGreater(len(files), 100)
        for path in files:
            self.assertIsNone(PRIVATE_KEY_RE.search(path.read_bytes()), path)

    def test_files_without_git(self):
        """The tests also run in an unpacked release."""
        with_git = repository_files()
        with mock.patch(__name__ + ".GIT", None):
            without = repository_files()
        self.assertEqual({path.relative_to(REPO) for path in with_git} - {path.relative_to(REPO) for path in without}, set())
        self.assertFalse([path for path in without if path.suffix == ".pyc" or ".git" in path.relative_to(REPO).parts])

    def test_the_search_finds_private_keys(self):
        for kind in (b"", b"OPENSSH ", b"RSA ", b"EC ", b"ENCRYPTED "):
            self.assertTrue(PRIVATE_KEY_RE.search(b"x\n-----BEGIN " + kind + b"PRIVATE" + b" KEY-----\n"))
        self.assertTrue(PRIVATE_KEY_RE.search(b"b3BlbnNzaC1rZXkt" + b"djEAAAAA"))


if __name__ == "__main__":
    unittest.main()
