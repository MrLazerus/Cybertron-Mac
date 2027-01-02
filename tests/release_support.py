"""Helpers for the release tests: throwaway signing keys, a minimal Cybertron folder, a release made of it.

Keys are made with the real ssh-keygen in the temporary directory of the test and are deleted with it.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import subprocess
import tarfile
import unittest
from pathlib import Path

from cybertron import team_library
from cybertron_common import release

REPO = "MrLazerus/Cybertron-Mac"
IDENTITY = release.Identity(REPO, "mac")
SHA = "0123456789abcdef0123456789abcdef01234567"

needs_ssh_keygen = unittest.skipUnless(os.access(release.SSH_KEYGEN, os.X_OK), "ssh-keygen not available")


class Key:
    """A throwaway Ed25519 pair in ``folder``."""

    def __init__(self, folder: Path, name: str = "key"):
        self.path = Path(folder) / name
        subprocess.run([release.SSH_KEYGEN, "-q", "-t", "ed25519", "-N", "", "-C", "throwaway", "-f", str(self.path)],
                       check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
        words = self.path.with_suffix(".pub").read_text().split()
        self.line = "%s %s %s\n" % (release.SIGNER_IDENTITY, words[0], words[1])
        self.signers = release.parse_signers(self.line.encode())
        self.fingerprint = self.signers[0].fingerprint

    def sign(self, data: bytes, namespace: str = release.SIGNATURE_NAMESPACE) -> bytes:
        return subprocess.run([release.SSH_KEYGEN, "-Y", "sign", "-f", str(self.path), "-n", namespace], input=data,
                              check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout


def write_tree(root: Path, version: str = "0.3.0", repo: str = REPO, edition: str = "mac", layout: int = 2,
               commit: str = SHA, signers: str = "") -> Path:
    """The files of a Cybertron folder that a release is checked against."""
    files = {name: '"""Part."""\n\n__version__ = "%s"\n' % version for name in release.VERSION_FILES}
    files[release.IDENTITY_FILE] = json.dumps({"schema": 1, "edition": edition, "repo": repo}) + "\n"
    files[release.PROVISION_FILE] = "#!/usr/bin/env bash\nLAYOUT_VERSION=%d\n" % layout
    files[release.COMMIT_FILE] = commit + "\n"
    files[release.SIGNERS_FILE] = signers
    for name, text in files.items():
        path = Path(root) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return Path(root)


def library_index(files: dict[str, str], **changes) -> dict:
    """The index of a library with one team, for ``files``. ``changes`` replace top-level fields."""
    def role(id: str, title: str, small: bool = True, **flags) -> dict:
        return {"id": id, "title": title, "summary": "Does the part of the %s." % title, "lead": False, "checker": False,
                "optional": False, "vision": False, "checks_in_small": False, "large": "sales/%s.large.md" % id,
                "small": "sales/%s.small.md" % id if small else None, **flags}

    data = {
        "schema": 1, "version": 3, "groups": [{"id": "growth", "label": "Growth"}],
        "teams": [{"id": "sales", "name": "Sales", "short": "Sales", "icon": "hand", "group": "growth", "description": "Sells.",
                   "internet": True, "code_tab": False, "sample_request": "Made up.",
                   "rules": {"large": "sales/team-rules.md", "small": "sales/team-rules.md"},
                   "roles": [role("lead", "Sales Lead", lead=True), role("writer", "Writer", small=False),
                             role("checker", "Checker", checker=True)]}],
        "common": {"large": "common/house-rules.md", "small": "common/house-rules.small.md"},
        "files": {name: {"sha256": hashlib.sha256(text.encode()).hexdigest(), "size": len(text.encode())}
                  for name, text in sorted(files.items())},
    }
    return dict(data, **changes)


def write_library(folder: Path, key: Key | None = None, **changes) -> dict:
    """A small library of team templates in ``folder``, signed when there is a ``key``. Returns its index."""
    names = ("common/house-rules.md", "common/house-rules.small.md", "sales/team-rules.md", "sales/lead.large.md",
             "sales/lead.small.md", "sales/writer.large.md", "sales/checker.large.md", "sales/checker.small.md")
    files = {name: "# %s\n\nCaf\u00e9.\n" % name for name in names}
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(text.encode())
    index = library_index(files, **changes)
    sign_library(folder, key, encode(index))
    return index


def sign_library(folder: Path, key: Key | None, raw: bytes | None = None) -> None:
    """Replace the index by ``raw`` if there is one, and its signatures by one of ``key``, or none."""
    if raw is not None:
        (folder / team_library.INDEX).write_bytes(raw)
    for name in team_library.SIGNATURES:
        (folder / name).unlink(missing_ok=True)
    if key:
        signature = key.sign(team_library.lf((folder / team_library.INDEX).read_bytes()), team_library.NAMESPACE)
        (folder / team_library.SIGNATURES[0]).write_bytes(signature)


def tar_gz(members: list, **options) -> bytes:
    """A tarball of ``(TarInfo or name, content or None for a folder)``."""
    plain = io.BytesIO()
    with tarfile.open(fileobj=plain, mode="w", format=tarfile.PAX_FORMAT, **options) as archive:
        for member, content in members:
            if isinstance(member, str):
                member = tarfile.TarInfo(member)
                member.mode = 0o644
                if content is None:
                    member.type, member.mode = tarfile.DIRTYPE, 0o755
            if content is not None:
                member.size = len(content)
            archive.addfile(member, io.BytesIO(content or b""))
    return gzip.compress(plain.getvalue(), mtime=0)


def pack(tree: Path, top: str) -> bytes:
    members: list = [(top, None)]
    for path in sorted(Path(tree).rglob("*")):
        members.append(("%s/%s" % (top, path.relative_to(tree).as_posix()), None if path.is_dir() else path.read_bytes()))
    return tar_gz(members)


def manifest_for(tarball: bytes, /, version: str = "0.3.0", **changes) -> dict:
    """A manifest as make_release.py writes it. ``changes`` replace top-level fields."""
    tag = "v" + version
    try:
        size, entries = release.measure(io.BytesIO(tarball))
    except (tarfile.TarError, OSError, EOFError, ValueError):
        size, entries = 1, 1
    data = {
        "schema": 1, "repo": REPO, "edition": "mac", "tag": tag, "version": version, "commit": SHA,
        "released_at": "2027-01-01T00:00:00Z", "expires_at": "2027-06-30T00:00:00Z",
        "tarball": {"name": "cybertron-mac-%s.tar.gz" % tag, "size": len(tarball),
                    "sha256": hashlib.sha256(tarball).hexdigest(), "unpacked_size": size, "entries": entries},
        "layout": 2, "manual": False, "manual_reason": "", "min_from": "0.2.0", "min_updater": "0.2.0",
        "launcher_min": {"mac": "0.2.0", "windows": "0.2.0"}, "notes": "What is new\n\n- this\n",
    }
    data.update(changes)
    return data


def encode(data: object) -> bytes:
    return json.dumps(data).encode()
