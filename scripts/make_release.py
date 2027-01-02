#!/usr/bin/env python3
"""Make and check the files of a GitHub release (SPEC section 11; the whole procedure: docs/RELEASING.md).

    .venv/bin/python scripts/make_release.py vX.Y.Z [--manual "reason"] [--valid-days N]
    .venv/bin/python scripts/make_release.py --verify dist/
    .venv/bin/python scripts/make_release.py --refresh vX.Y.Z

The first form writes the tarball and manifest.json of an existing tag to dist/. Everything comes from the
tag, nothing from uncommitted files. A tag with a hostgpu/ folder takes two rounds: the first one leaves
dist/host-bundle.tar, the files for the computer outside the programs' machine, to be signed. The same command
again puts them and their signature into the tarball, which the signed manifest then covers. --verify checks a
signed dist/ with the code that an installation uses.
--refresh gives the manifest in dist/ a new expiry date and changes nothing else; it must be signed again.

This script does not sign, tag, upload or use the network, and never asks for a key.
"""
from __future__ import annotations

import argparse
import contextlib
import gzip
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import sys
import tarfile
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import check_compat
from check_compat import (LIMITS_FILE, REPO, Failed, commit_of, earlier_tags, git, read_from, read_limits, release_tags,
                          same_layout)
from cybertron_common import release

sys.path.insert(0, str(REPO / "server"))

from cybertron import team_library  # noqa: E402

LIBRARY = "server/cybertron/team_library_files/"
NOTES_FILE = "docs/releases/%s.md"
HOST_BUNDLE = "host-bundle.tar"
HOST_SIGNATURES = (HOST_BUNDLE + ".sig", HOST_BUNDLE + ".sig2")     # as for the manifest: two during a change of keys
HOST_FOLDER = "hostgpu/"                    # in the release, and so in /opt/cybertron after an upgrade
VALID_DAYS = 180
MAX_VALID_DAYS = 365


class Stop(Exception):
    """A release that is not made or not in order, with the reason."""


def now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def render(data: dict) -> bytes:
    """The bytes that are signed."""
    return json.dumps(data, indent=1).encode("ascii") + b"\n"


def tag_commit(repo: Path, tag: str) -> str:
    """The commit of an annotated tag."""
    release.parse_tag(tag)
    name = "refs/tags/" + tag
    try:
        kind = git(repo, "cat-file", "-t", name).decode().strip()
    except Failed:
        raise Stop("there is no tag %s in this checkout" % tag) from None
    if kind != "tag":
        raise Stop("%s is not an annotated tag; make it with: git tag -a %s <commit>" % (tag, tag))
    return commit_of(repo, name)


def need_newest(repo: Path, tag: str) -> None:
    """Installations look at the newest release only, and refuse an older one after they have seen it. And
    somebody who removed a later release from GitHub must not get a fresh signature for the one before it."""
    version = release.parse_version(release.parse_tag(tag))
    later = [name for name in release_tags(repo) if release.parse_version(name[1:]) > version]
    if later:
        raise Stop("%s is not the newest release, there is a tag %s. If you did not make that tag, find out who did, and sign "
                   "nothing until then. If you published it, make a release with a higher version, or refresh that one. If "
                   "you never published it, delete it first: git tag -d %s" % (tag, later[-1], later[-1]))


def signers_at(repo: Path, tag: str) -> tuple[release.Signer, ...]:
    """The keys an installation of that release trusts."""
    try:
        return release.parse_signers(read_from(repo, tag)(release.SIGNERS_FILE))
    except Failed:                              # no such file
        return ()


# --- the files for the computer -----------------------------------------------------------------

_OWN = r"hostgpu/cybertron_hostgpu/(?:backends/)?[A-Za-z0-9_]+\."
# What the computer gets: (path in the release, name in the bundle). mac/cybertron has the same list of names
# (gpu_bundle_name) and refuses every other one.
_TAKEN = {
    "mac": (
        (r"mac/(cybertron|cybertron\.icns|lima\.yaml\.in|register-provider\.py|(?:gpu-install|gpu-models|local-llm-models)\.json)", r"\1"),
        (_OWN + r"(?:py|sb\.in)", r"\g<0>")),
    "windows": (
        (r"windows/([A-Z][A-Za-z-]+\.ps1|cybertron\.ico|gpu-distro\.sh|(?:gpu-install|gpu-models|local-llm-models)\.json)", r"\1"),
        (_OWN + r"(?:py|sh|json|service)", r"\g<0>")),
}
_SHARED = (
    (r"vm/(release-signers)", r"\1"),
    (r"common/(cybertron_common/(?:__init__|hostgpu)\.py)", r"hostgpu/\1"),
)
_LEFT_OUT = {"mac": r"mac/(?:README\.md|make-icon\.sh)", "windows": r"windows/(?:README\.md|make-icon\.py|tests/.+)"}
_NEEDED = {
    "mac": ("cybertron", "gpu-install.json", "gpu-models.json"),
    "windows": ("Start-Cybertron.ps1", "Cybertron-Gpu.ps1", "gpu-distro.sh", "gpu-install.json", "gpu-models.json"),
}
_NEEDED_BY_ALL = ("release-signers", "hostgpu/cybertron_common/__init__.py", "hostgpu/cybertron_common/hostgpu.py",
                  "hostgpu/cybertron_hostgpu/__init__.py", "hostgpu/cybertron_hostgpu/__main__.py")


def host_name(edition: str, path: str) -> str:
    """The name of a file of the release in the bundle of ``edition``, "" when it does not belong there. A file in
    hostgpu/ or in the folder of the edition that no rule knows is an error: somebody has to decide about it."""
    for pattern, name in _TAKEN[edition] + _SHARED:
        match = re.fullmatch(pattern, path)
        if match:
            return match.expand(name)
    for_others = any(re.fullmatch(pattern, path) for other in _TAKEN for pattern, _ in _TAKEN[other])
    if path.startswith((HOST_FOLDER, edition + "/")) and not for_others and not re.fullmatch(_LEFT_OUT[edition], path):
        raise Stop("%s is not a file that the computer may get with an upgrade; see host_name in make_release.py" % path)
    return ""


def host_bundle(tarball: Path, edition: str, version: str) -> bytes | None:
    """The files for the computer, taken from the release as it will be unpacked. None when it has no hostgpu/ folder.
    The same release gives the same bytes: sorted names, no times, no owners."""
    files: dict[str, bytes] = {}
    with tarfile.open(tarball, "r:gz") as archive:
        members = {member.name.partition("/")[2]: member for member in archive.getmembers() if not member.isdir()}
        for name in (HOST_BUNDLE, HOST_SIGNATURES[0]):      # in the finished release
            members.pop(HOST_FOLDER + name, None)
        if not any(path.startswith(HOST_FOLDER) for path in members):
            return None
        for path, member in members.items():
            name = host_name(edition, path)
            if name:
                if not member.isreg():
                    raise Stop("%s is not an ordinary file" % path)
                files[name] = archive.extractfile(member).read()
    missing = [name for name in _NEEDED[edition] + _NEEDED_BY_ALL if name not in files]
    if missing:
        raise Stop("files for the computer are missing: %s" % ", ".join(missing))
    files["VERSION"] = version.encode("ascii") + b"\n"
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as bundle:
        for name, content in sorted(files.items()):
            bundle.addfile(_member(name, content, mode=0o755 if name == "cybertron" else 0o644), io.BytesIO(content))
    return out.getvalue()


def _member(name: str, content: bytes, mode: int = 0o644, mtime: int = 0) -> tarfile.TarInfo:
    member = tarfile.TarInfo(name)
    member.size, member.mode, member.mtime, member.uname, member.gname = len(content), mode, mtime, "root", "root"
    return member


def split_signatures(raw: bytes) -> list[bytes]:
    """The signatures in the one file that is shipped: one, or two during a change of keys."""
    found = re.findall(rb"-----BEGIN SSH SIGNATURE-----\n[A-Za-z0-9+/=\n]+-----END SSH SIGNATURE-----\n", raw)
    if b"".join(found) != raw or not 1 <= len(found) <= len(HOST_SIGNATURES):
        raise Stop("%s is not a signature" % HOST_SIGNATURES[0])
    return found


def host_signature(dist: Path, bundle: bytes, signers: tuple[release.Signer, ...]) -> bytes | None:
    """What the owner signed since the first round, as the one file that is shipped. None when there is nothing yet."""
    made = dist / HOST_BUNDLE
    signatures = [(dist / name).read_bytes() for name in HOST_SIGNATURES if (dist / name).exists()]
    if (made.exists() or signatures) and (not made.exists() or made.read_bytes() != bundle):
        raise Stop("%s is not the one that belongs to this release; empty %s and start again" % (made, dist))
    if not signatures:
        return None
    raw = b"".join(signatures)
    check_host_signature(bundle, raw, signers)
    return raw


def check_host_signature(bundle: bytes, raw: bytes, signers: tuple[release.Signer, ...]) -> release.Signer:
    """The computer does the same, with the keys it has and with those in the bundle."""
    try:
        return release.verify_signature(bundle, split_signatures(raw), signers, release.HOST_NAMESPACE)
    except release.ReleaseError as exc:
        raise Stop("%s is not signed with a key in %s: %s" % (HOST_BUNDLE, release.SIGNERS_FILE, exc.in_full())) from None


def has_host_files(repo: Path, tag: str) -> bool:
    return bool(git(repo, "ls-tree", "--name-only", tag, HOST_FOLDER))


# --- the tarball ------------------------------------------------------------------------------

def make_tarball(repo: Path, commit: str, top: str, target: Path, more: dict[str, bytes] | None = None) -> None:
    """git archive of the commit, and the files of ``more`` in folders that it has. The settings of the person who
    runs this do not matter: the same rights and line ends for everybody, and no time in the compressed file."""
    own = repo / git(repo, "rev-parse", "--git-path", "info/attributes").decode().strip()
    if own.exists() and own.read_bytes().strip():
        raise Stop("%s could change what is in the release; move it away first" % own)
    with tempfile.TemporaryFile() as plain:
        git(repo, "archive", "--format=tar", "--prefix=%s/" % top, commit, out=plain)
        plain.seek(0)
        if more:
            with tarfile.open(fileobj=plain, mode="a", format=tarfile.PAX_FORMAT) as archive:
                made = int(archive.getmembers()[0].mtime)       # the time of the commit, as for all the others
                for name, content in more.items():
                    archive.addfile(_member("%s/%s" % (top, name), content, mtime=made), io.BytesIO(content))
            plain.seek(0)
        with open(target, "wb") as out, gzip.GzipFile(filename="", mode="wb", fileobj=out, mtime=0) as packed:
            shutil.copyfileobj(plain, packed)


def check_library(read: Callable[[str], bytes], signers: tuple[release.Signer, ...]) -> None:
    """The team templates of a release: every file is the one in their index, and the index is signed with a key of
    that release. Otherwise an installation would offer no team. ``read`` is that of release.describe_tree."""
    def file(name: str) -> bytes:
        try:
            return read(LIBRARY + name)
        except Failed as exc:
            raise FileNotFoundError(str(exc)) from None

    try:
        file(team_library.INDEX)
    except FileNotFoundError:
        return                                  # a version without team templates
    library = team_library.open_library(file, signers, official=True)
    index = LIBRARY + team_library.INDEX
    sign = ("With the release key: ssh-keygen -Y sign -f <key> -n %s %s. Commit %s.sig and make the tag again (docs/RELEASING.md)"
            % (team_library.NAMESPACE, index, index))
    if library.detail:
        raise Stop("the team templates do not match their index: %s. Look at what changed, run scripts/make_templates.py, and "
                   "sign the new index. %s" % (library.detail, sign))
    if library.problem:
        raise Stop("%s %s" % (library.signature["text"], sign))
    if library.signature["state"] != "signed":
        raise Stop("the signature of the team templates cannot be checked here: %s is missing or does not work" % release.SSH_KEYGEN)


def check_code(tarball: Path, manifest: release.Manifest, folder: Path) -> Path:
    """What an installation does with the tarball, up to the moment before the code would run."""
    with open(tarball, "rb") as handle:
        code = release.extract(handle, manifest, folder / "code")
    release.check_tree(code, manifest)
    return code


def build(repo: Path, tag: str, dist: Path, *, manual: str = "", valid_days: int = VALID_DAYS,
          clock: Callable[[], datetime] = now, say: Callable[[str], None] = print) -> Path:
    """Write the tarball and manifest.json of ``tag`` to ``dist``. Returns the path of the file to sign next: the
    manifest, or in the first of two rounds the files for the computer."""
    commit = tag_commit(repo, tag)
    version = release.parse_tag(tag)
    need_newest(repo, tag)
    if dist.exists() and any(path.name not in (HOST_BUNDLE, *HOST_SIGNATURES) for path in dist.iterdir()):
        raise Stop("%s is not empty; move its content away first" % dist)
    read = read_from(repo, commit)
    tree = release.describe_tree(read)
    if tree.version != version:
        raise Stop("the tag is %s, but the code in it has version %s" % (tag, tree.version))
    signers = release.parse_signers(read(release.SIGNERS_FILE))
    if not signers:
        raise Stop("%s has no key, so nobody could check this release" % release.SIGNERS_FILE)
    try:
        notes = read(NOTES_FILE % tag).decode("utf-8").strip() + "\n"
    except (Failed, UnicodeDecodeError):
        raise Stop("the tag has no readable release notes, %s" % (NOTES_FILE % tag)) from None
    if not notes.strip():
        raise Stop("the release notes are empty")
    limits = read_limits(read(LIMITS_FILE))
    check_library(read, signers)

    history = earlier_tags(repo, version, commit)
    if history:
        count = git(repo, "rev-list", "--count", "%s..%s" % (history[-1], commit)).decode().strip()
        say("%s is commit %s. Commits since %s: %s (git log %s..%s)" % (tag, commit, history[-1], count, history[-1], tag))
    else:
        say("%s is commit %s. There is no earlier release in its history." % (tag, commit))
    if history and not manual:
        before = release.read_layout(read_from(repo, history[-1]))
        if before != tree.layout:
            raise Stop("the layout of the installation changed from %d (%s) to %d. Such a release cannot be installed "
                       "from the web; mark it with --manual \"reason\"" % (before, history[-1], tree.layout))
    tags = earlier_tags(repo, version, commit, limits["min_from"])
    strangers = [name for name in earlier_tags(repo, version, None, limits["min_from"]) if name not in tags]
    if manual:
        say("Marked as manual: not checked against older versions, and no installation offers it from the web.")
        if strangers:
            say("WARNING: not in the history of %s, so what they changed may be missing in it: %s" % (tag, ", ".join(strangers)))
    else:
        if strangers:
            raise Stop("%s is not in the history of %s, so its code is not run and nothing is known about an upgrade from it. "
                       "If you did not make that tag, find out who did, and delete it. If you published it, merge it first; "
                       "git merge -s ours %s leaves the code as it is" % (strangers[0], tag, strangers[0]))
        tags = same_layout(repo, tags, tree.layout, say)
        say("Older versions that can upgrade to %s from the web: %s" % (tag, ", ".join(tags) or "none yet"))
        if check_compat.check(repo, commit, tags, say):
            raise Stop("an older version does not work with the data of this one, so a failed upgrade could not be "
                       "undone. Fix that, raise min_from in %s, or mark the release with --manual \"reason\"" % LIMITS_FILE)

    edition, released = tree.identity.edition, clock()
    name = release.tarball_name(edition, tag)
    with tempfile.TemporaryDirectory(prefix="cybertron-dist-") as made:
        folder = Path(made)
        top = name[:-len(".tar.gz")]
        make_tarball(repo, commit, top, folder / name)
        bundle = host_bundle(folder / name, edition, version)
        if bundle is None and dist.exists() and any(dist.iterdir()):
            raise Stop("%s is not empty; move its content away first" % dist)
        if bundle is not None:
            signature = host_signature(dist, bundle, signers)
            if signature is None:
                dist.mkdir(parents=True, exist_ok=True)
                (dist / HOST_BUNDLE).write_bytes(bundle)
                say("Made %s, the files for the computer. They have to be signed first." % HOST_BUNDLE)
                return dist / HOST_BUNDLE
            make_tarball(repo, commit, top, folder / name, {
                HOST_FOLDER + HOST_BUNDLE: bundle, HOST_FOLDER + HOST_SIGNATURES[0]: signature})
        with open(folder / name, "rb") as handle:
            unpacked_size, entries = release.measure(handle)
            handle.seek(0)
            sha256 = hashlib.file_digest(handle, "sha256").hexdigest()
        raw = render({
            "schema": release.SCHEMA, "repo": tree.identity.repo, "edition": edition, "tag": tag, "version": version,
            "commit": commit, "released_at": release.format_time(released),
            "expires_at": release.format_time(released + timedelta(days=valid_days)),
            "tarball": {"name": name, "size": (folder / name).stat().st_size, "sha256": sha256,
                        "unpacked_size": unpacked_size, "entries": entries},
            "layout": tree.layout, "manual": bool(manual), "manual_reason": manual, **limits, "notes": notes})
        code = check_code(folder / name, release.parse_manifest(raw), folder)
        check_library(team_library.folder_reader(code), signers)        # again: an attribute can change a file in an archive
        dist.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(folder / name, dist / name)
        (dist / release.MANIFEST).write_bytes(raw)
        for made in (HOST_BUNDLE, *HOST_SIGNATURES):        # in the tarball now, and not to be published beside it
            (dist / made).unlink(missing_ok=True)
    say("Made %s: %d files and folders, valid until %s" % (
        name, entries, release.format_time(released + timedelta(days=valid_days))[:10]))
    return dist / release.MANIFEST


def read_dist(dist: Path) -> tuple[bytes, dict[str, bytes]]:
    """(manifest, signature files by name), with the size limits an installation has."""
    def content(name: str, limit: int) -> bytes:
        raw = (dist / name).read_bytes()
        if len(raw) > limit:
            raise Stop("%s is too large" % name)
        return raw

    try:
        raw = content(release.MANIFEST, release.MAX_MANIFEST)
    except OSError:
        raise Stop("there is no %s in %s" % (release.MANIFEST, dist)) from None
    return raw, {name: content(name, release.MAX_SIGNATURE) for name in release.SIGNATURES if (dist / name).exists()}


def open_dist(repo: Path, dist: Path, tag: str | None = None) -> tuple[release.Release, dict[str, bytes]]:
    """The signed manifest in ``dist``, accepted with the keys and for the repository of this checkout."""
    raw, signatures = read_dist(dist)
    signers = release.parse_signers((repo / release.SIGNERS_FILE).read_bytes())
    identity = release.parse_identity((repo / release.IDENTITY_FILE).read_bytes())
    found = release.open_release(raw, list(signatures.values()), signers, identity, tag)
    if tag_commit(repo, found.manifest.tag) != found.manifest.commit:
        raise Stop("the tag %s is another commit than the one in the manifest" % found.manifest.tag)
    return found, signatures


def verify(repo: Path, dist: Path, *, clock: Callable[[], datetime] = now, say: Callable[[str], None] = print) -> None:
    """Everything an installation checks, and a few mistakes that can only be noticed here."""
    found, signatures = open_dist(repo, dist)
    manifest = found.manifest
    release.check_fresh(manifest, clock=clock())
    expected = {release.MANIFEST, manifest.tarball_name, *signatures}
    others = sorted(path.name for path in dist.iterdir() if path.name not in expected and not path.name.startswith("."))
    if others:
        raise Stop("%s contains something that is not part of this release: %s" % (dist, ", ".join(others)))
    if not (dist / manifest.tarball_name).is_file():
        raise Stop("%s is missing" % manifest.tarball_name)
    with tempfile.TemporaryDirectory(prefix="cybertron-verify-") as folder:
        code = check_code(dist / manifest.tarball_name, manifest, Path(folder))
        contained = release.parse_signers((code / release.SIGNERS_FILE).read_bytes())
        bundle = host_bundle(dist / manifest.tarball_name, manifest.edition, manifest.version)
        shipped, host_signed = ((code / HOST_FOLDER / made).read_bytes() if (code / HOST_FOLDER / made).is_file() else None
                                for made in (HOST_BUNDLE, HOST_SIGNATURES[0]))
        check_library(team_library.folder_reader(code), contained)
    if shipped != bundle or (bundle is None) != (host_signed is None):
        raise Stop("the files for the computer (%s) are missing, or are not those of this release" % HOST_BUNDLE)
    if bundle is not None:
        say("%s: signed with %s" % (HOST_BUNDLE, check_host_signature(bundle, host_signed, contained).fingerprint))
    try:
        # After an upgrade this file decides about the next release, and the updater checks this one with it.
        release.verify_signature(found.raw, list(signatures.values()), contained)
    except release.ReleaseError as exc:
        raise Stop("the release does not match the keys it contains (%s): %s" % (release.SIGNERS_FILE, exc.in_full())) from None

    known, strangers, computers = contained, [], []
    from_web = [] if manifest.manual else same_layout(
        repo, earlier_tags(repo, manifest.version, manifest.commit, manifest.min_from), manifest.layout)
    for tag in earlier_tags(repo, manifest.version, manifest.commit):
        older = signers_at(repo, tag)
        known += tuple(signer for signer in older if signer not in known)
        if tag in from_web:
            try:
                release.verify_signature(found.raw, list(signatures.values()), older)
            except release.ReleaseError:
                strangers.append(tag)
            if bundle is not None and has_host_files(repo, tag):
                try:
                    check_host_signature(bundle, host_signed, older)
                except Stop:
                    computers.append(tag)
    if strangers:
        say("WARNING: installations of %s do not know the key of this release. They cannot upgrade to it from the "
            "web, only by hand." % ", ".join(strangers))
    if computers:
        say("WARNING: computers with the files of %s do not know the key of %s. An upgrade from the web does not reach "
            "them, only one by hand." % (", ".join(computers), HOST_BUNDLE))
    for name, signature in signatures.items():          # one is enough to install, but a bad one is a mistake
        try:
            signer = release.verify_signature(found.raw, [signature], known)
        except release.ReleaseError as exc:
            raise Stop("%s: %s" % (name, exc.in_full())) from None
        say("%s: signed with %s" % (name, signer.fingerprint))
    for signature in split_signatures(host_signed) if host_signed else ():
        check_host_signature(bundle, signature, known)
    say("%s (%s, commit %s) is in order. Released %s, expires %s.%s" % (
        manifest.tag, manifest.repo, manifest.commit, release.format_time(manifest.released_at)[:10],
        release.format_time(manifest.expires_at)[:10],
        " To be installed by hand: " + manifest.manual_reason if manifest.manual else ""))


def refresh(repo: Path, tag: str, dist: Path, *, valid_days: int = VALID_DAYS, clock: Callable[[], datetime] = now,
            say: Callable[[str], None] = print) -> None:
    """A new expiry date for the published manifest in ``dist``. Its signature is checked first: what is signed
    again must be what was signed before, not something that was put in its place. The list of keys comes from
    the checkout, and so perhaps from the same person as the manifest: only the owner can tell whose key it is."""
    need_newest(repo, tag)
    found, signatures = open_dist(repo, dist, tag)
    say("%s is commit %s, and its manifest was signed with %s. If that is not your key, somebody else made it: do not sign it."
        % (tag, found.manifest.commit, found.signer.fingerprint))
    expires = clock() + timedelta(days=valid_days)
    if expires <= found.manifest.expires_at:
        raise Stop("the manifest is already valid until %s" % release.format_time(found.manifest.expires_at))
    data = json.loads(found.raw)
    data["expires_at"] = release.format_time(expires)
    raw = render(data)
    if release.parse_manifest(raw)._replace(expires_at=found.manifest.expires_at) != found.manifest:
        raise Stop("more than the expiry date would change")
    for name in signatures:                     # they belong to the old date
        (dist / name).unlink()
    (dist / release.MANIFEST).write_bytes(raw)
    say("%s is now valid until %s. Removed, because they belong to the old date: %s. Sign again with the same keys." % (
        tag, data["expires_at"][:10], ", ".join(signatures)))


def _shown(path: Path) -> str:
    with contextlib.suppress(ValueError):
        return os.path.relpath(path)
    return str(path)


def main(argv: list[str] | None = None) -> int:
    check_compat.need_python()
    parser = argparse.ArgumentParser(description="Make and check the files of a GitHub release. See docs/RELEASING.md.")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("tag", nargs="?", metavar="vX.Y.Z", help="make dist/ from this annotated tag")
    action.add_argument("--verify", metavar="DIR", type=Path, help="check a signed release")
    action.add_argument("--refresh", metavar="vX.Y.Z", help="give the published manifest in dist/ a new expiry date")
    parser.add_argument("--manual", metavar="REASON",
                        help="this release has to be installed by hand; the text tells the user why and how")
    parser.add_argument("--valid-days", type=int, default=VALID_DAYS, metavar="N",
                        help="days until the manifest expires (default %d, at most %d)" % (VALID_DAYS, MAX_VALID_DAYS))
    parser.add_argument("--dist", type=Path, default=REPO / "dist", help="output folder (default: dist/)")
    args = parser.parse_args(argv)
    if not 1 <= args.valid_days <= MAX_VALID_DAYS:
        parser.error("--valid-days must be between 1 and %d" % MAX_VALID_DAYS)
    if args.manual is not None and not args.tag:
        parser.error("--manual belongs to making a release")
    if args.manual is not None and not args.manual.strip():
        parser.error("--manual needs a reason")     # without one the release would be offered from the web
    try:
        if args.verify:
            verify(REPO, args.verify)
            return 0
        if args.refresh:
            refresh(REPO, args.refresh, args.dist, valid_days=args.valid_days)
        else:
            made = build(REPO, args.tag, args.dist, manual=(args.manual or "").strip(), valid_days=args.valid_days)
            if made.name == HOST_BUNDLE:
                print("\nNext, with the release key, and then the same command again:\n"
                      "  ssh-keygen -Y sign -f <key> -n %s \"%s\"\n"
                      "  .venv/bin/python scripts/make_release.py %s" % (
                          release.HOST_NAMESPACE, _shown(made), shlex.join(sys.argv[1:] if argv is None else argv)))
                return 0
    except (Stop, Failed, release.ReleaseError, OSError) as exc:
        print("Stopped: %s" % (exc.in_full() if isinstance(exc, release.ReleaseError) else exc), file=sys.stderr)
        return 1
    print("\nNext, with the release key:\n"
          "  ssh-keygen -Y sign -f <key> -n %s \"%s\"\n"
          "  .venv/bin/python scripts/make_release.py --verify \"%s\"" % (
              release.SIGNATURE_NAMESPACE, _shown(args.dist / release.MANIFEST), _shown(args.dist)))
    return 0


if __name__ == "__main__":
    check_compat.stop_everything_on_sigterm()
    sys.exit(main())
