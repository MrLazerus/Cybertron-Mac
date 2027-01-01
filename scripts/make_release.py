#!/usr/bin/env python3
"""Make and check the files of a GitHub release (SPEC section 11; the whole procedure: docs/RELEASING.md).

    .venv/bin/python scripts/make_release.py vX.Y.Z [--manual "reason"] [--valid-days N]
    .venv/bin/python scripts/make_release.py --verify dist/
    .venv/bin/python scripts/make_release.py --refresh vX.Y.Z

The first form writes the tarball and manifest.json of an existing tag to dist/. Everything comes from the
tag, nothing from uncommitted files. --verify checks a signed dist/ with the code that an installation uses.
--refresh gives the manifest in dist/ a new expiry date and changes nothing else; it must be signed again.

This script does not sign, tag, upload or use the network, and never asks for a key.
"""
from __future__ import annotations

import argparse
import contextlib
import gzip
import hashlib
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import check_compat
from check_compat import (LIMITS_FILE, REPO, Failed, commit_of, earlier_tags, git, read_from, read_limits, release_tags,
                          same_layout)
from cybertron_common import release

NOTES_FILE = "docs/releases/%s.md"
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


def make_tarball(repo: Path, commit: str, top: str, target: Path) -> None:
    """git archive of the commit. The settings of the person who runs this do not matter: the same rights and
    line ends for everybody, and no time in the compressed file."""
    own = repo / git(repo, "rev-parse", "--git-path", "info/attributes").decode().strip()
    if own.exists() and own.read_bytes().strip():
        raise Stop("%s could change what is in the release; move it away first" % own)
    with tempfile.TemporaryFile() as plain:
        git(repo, "archive", "--format=tar", "--prefix=%s/" % top, commit, out=plain)
        plain.seek(0)
        with open(target, "wb") as out, gzip.GzipFile(filename="", mode="wb", fileobj=out, mtime=0) as packed:
            shutil.copyfileobj(plain, packed)


def check_code(tarball: Path, manifest: release.Manifest, folder: Path) -> Path:
    """What an installation does with the tarball, up to the moment before the code would run."""
    with open(tarball, "rb") as handle:
        code = release.extract(handle, manifest, folder / "code")
    release.check_tree(code, manifest)
    return code


def build(repo: Path, tag: str, dist: Path, *, manual: str = "", valid_days: int = VALID_DAYS,
          clock: Callable[[], datetime] = now, say: Callable[[str], None] = print) -> Path:
    """Write the tarball and manifest.json of ``tag`` to ``dist``. Returns the manifest's path."""
    commit = tag_commit(repo, tag)
    version = release.parse_tag(tag)
    need_newest(repo, tag)
    if dist.exists() and any(dist.iterdir()):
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
        make_tarball(repo, commit, name[:-len(".tar.gz")], folder / name)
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
        check_code(folder / name, release.parse_manifest(raw), folder)
        dist.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(folder / name, dist / name)
        (dist / release.MANIFEST).write_bytes(raw)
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
    try:
        # After an upgrade this file decides about the next release, and the updater checks this one with it.
        release.verify_signature(found.raw, list(signatures.values()), contained)
    except release.ReleaseError as exc:
        raise Stop("the release does not match the keys it contains (%s): %s" % (release.SIGNERS_FILE, exc.in_full())) from None

    known, strangers = contained, []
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
    if strangers:
        say("WARNING: installations of %s do not know the key of this release. They cannot upgrade to it from the "
            "web, only by hand." % ", ".join(strangers))
    for name, signature in signatures.items():          # one is enough to install, but a bad one is a mistake
        try:
            signer = release.verify_signature(found.raw, [signature], known)
        except release.ReleaseError as exc:
            raise Stop("%s: %s" % (name, exc.in_full())) from None
        say("%s: signed with %s" % (name, signer.fingerprint))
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
            build(REPO, args.tag, args.dist, manual=(args.manual or "").strip(), valid_days=args.valid_days)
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
