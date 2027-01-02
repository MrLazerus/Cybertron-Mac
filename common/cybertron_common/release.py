"""Signed releases: format, signature, download and checks (SPEC section 11).

A release on GitHub consists of ``cybertron-<edition>-vX.Y.Z.tar.gz``, ``manifest.json`` and
``manifest.json.sig`` (``ssh-keygen -Y sign``), sometimes also ``manifest.json.sig2`` from a second key.
The signature covers the manifest, and the manifest names the size and SHA-256 of the tarball.

Inside the tarball may be ``hostgpu/host-bundle.tar`` and its ``.sig``: the files for the computer outside the
programs' machine. That side does not see the manifest, so they have a signature of their own, by the same keys and
with another namespace. For an installation they are two ordinary files of the release.

The caller works through these steps in order and stops at the first ReleaseError:

  1. ``fetch_latest``      download the manifest, check its signature over the raw bytes, and only then parse
                           it; repository, edition and, when one was asked for, the tag must match
  2. ``check_fresh``       not expired, not older than what was already seen, not from the future
  3. ``check_upgrade``     newer than what is installed and installable without manual steps
  4. ``download_tarball``  to a file, not more than the signed size
  5. ``extract``           the file must have exactly the signed size and SHA-256; regular files and
                           directories only, exactly as many as the manifest states
  6. ``check_tree``        version, edition, layout and commit in the code are those of the manifest

Nothing from a download is executed here. The keys are always an argument and there is no default: the
caller reads the signers file it trusts. No environment variable changes what is accepted.

When another process does the download (``download_manifest``, ``download_tarball``), its word counts for
nothing: the process that installs calls ``open_release`` and ``extract`` itself, on bytes and files that only
it can write. ``download_tarball`` and ``extract`` pass on an OSError when this machine cannot write the files.

Standard library only, and no import from the rest of Cybertron: the updater keeps a copy of this one
file. make_release.py uses the same code to check a release before it is published.
"""

from __future__ import annotations

import base64
import contextlib
import gzip
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import socket
import ssl
import stat
import subprocess
import tarfile
import tempfile
import time
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import BinaryIO, Callable, Iterator, NamedTuple
from urllib.parse import urljoin, urlsplit

SCHEMA = 1
SIGNER_IDENTITY = "release@cybertron"       # first word of every line in the signers file
SIGNATURE_NAMESPACE = "cybertron-release"   # a signature made for anything else does not count
HOST_NAMESPACE = "cybertron-host-bundle"    # the files for the computer, signed on their own
SSH_KEYGEN = "/usr/bin/ssh-keygen"          # a fixed path, not a search through PATH

MANIFEST = "manifest.json"
SIGNATURES = ("manifest.json.sig", "manifest.json.sig2")    # one valid signature is enough
EDITIONS = ("mac", "windows")

MAX_MANIFEST = 256 * 1024
MAX_SIGNATURE = 4 * 1024
MAX_TARBALL = 100 * 1024 * 1024
MAX_UNPACKED = 1024 * 1024 * 1024
MAX_ENTRIES = 100_000
MAX_NOTES = 20_000                          # characters
MAX_REASON = 500
MAX_AHEAD = timedelta(hours=48)             # a release date further ahead of the clock is refused

# Download limits
HOST = "github.com"
_ASSET_HOST_RE = re.compile(r"(?:[a-z0-9-]{1,63}\.){1,3}githubusercontent\.com")
USER_AGENT = "Cybertron-Updater"            # no version: it would tell everybody what is installed
CA_FILE = "/etc/ssl/certs/ca-certificates.crt"      # the system store on Ubuntu
MAX_REDIRECTS = 5
CONNECT_SECONDS = 10                        # for each address, and for the TLS handshake
SMALL_SECONDS = 30                          # manifest or signature, everything included
TARBALL_SECONDS = 15 * 60
SLOW_SECONDS = 60                           # the tarball is given up when it stays below
SLOW_BYTES_PER_SECOND = 10 * 1024           # this rate for that long
_CHUNK = 64 * 1024

_NUMBER = r"(?:0|[1-9][0-9]{0,3})"
_VERSION_RE = re.compile(r"(%s)\.(%s)\.(%s)" % (_NUMBER, _NUMBER, _NUMBER))
_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_-][A-Za-z0-9._-]{0,99}")
_TIME_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_ARMOR_RE = re.compile(rb"-----BEGIN SSH SIGNATURE-----\r?\n([A-Za-z0-9+/=\r\n]+)-----END SSH SIGNATURE-----\s*")
_KEY_TYPE = b"ssh-ed25519"


class ReleaseError(Exception):
    """A release that is not accepted. ``code`` is a fixed word for programs, the text is for the user, and
    ``detail`` is for a log, or folded away: it says more, but only to somebody who knows Python or HTTP."""

    def __init__(self, code: str, message: str, detail: str = ""):
        super().__init__(message)
        self.code = code
        self.detail = detail

    def in_full(self) -> str:
        """Both, for a log or a terminal."""
        return "%s [%s]" % (self, self.detail) if self.detail else str(self)


def technical(exc: BaseException) -> str:
    """An exception as one line of a log. Part of its text can come from a server."""
    text = "%s: %s" % (type(exc).__name__, exc)
    return "".join(c if c.isprintable() else " " for c in text)[:300].rstrip(" :")


# --- versions, times, identity ----------------------------------------------------------------

def parse_version(text: str) -> tuple[int, int, int]:
    """``"1.2.3"`` -> ``(1, 2, 3)``. ASCII digits, no leading zeros, at most four digits each."""
    match = _VERSION_RE.fullmatch(text) if isinstance(text, str) else None
    if not match:
        raise ReleaseError("version", "%r is not a version number like 1.2.3" % (text,))
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def parse_tag(tag: str) -> str:
    """``"v1.2.3"`` -> ``"1.2.3"``."""
    if not isinstance(tag, str) or not tag.startswith("v"):
        raise ReleaseError("version", "%r is not a release tag like v1.2.3" % (tag,))
    parse_version(tag[1:])
    return tag[1:]


def parse_time(text: str) -> datetime:
    """``"2027-01-01T00:00:00Z"``, exactly this form."""
    if isinstance(text, str) and _TIME_RE.fullmatch(text):
        with contextlib.suppress(ValueError):       # 31 February
            return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    raise ReleaseError("manifest", "%r is not a UTC time like 2027-01-01T00:00:00Z" % (text,))


def format_time(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Identity(NamedTuple):
    """Content of vm/release.json: which edition this code is, and the one repository it is updated from."""
    repo: str
    edition: str


def parse_identity(raw: bytes) -> Identity:
    data = _load_json(raw, "vm/release.json")
    _expect(_integer(data, "schema", 1, 9999) == SCHEMA, "vm/release.json has an unknown format")
    identity = Identity(_text(data, "repo", 140), _text(data, "edition", 20))
    _expect(_REPO_RE.fullmatch(identity.repo), "vm/release.json names no valid repository")
    _expect(identity.edition in EDITIONS, "vm/release.json names an unknown edition")
    return identity


# --- keys and signatures ----------------------------------------------------------------------

class Signer(NamedTuple):
    key: str                # the public key, base64
    fingerprint: str        # as ssh-keygen -l prints it


def fingerprint(blob: bytes) -> str:
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")


def _ssh_string(blob: bytes) -> tuple[bytes, bytes]:
    """The first length-prefixed string of an SSH structure, and the rest."""
    length = int.from_bytes(blob[:4], "big")
    if len(blob) < 4 + length:
        raise ValueError("cut off")
    return blob[4:4 + length], blob[4 + length:]


def parse_signers(raw: bytes) -> tuple[Signer, ...]:
    """The keys in a signers file. Empty when it has none. Lines are ``release@cybertron ssh-ed25519 <key>``,
    with an optional comment; blank lines and # comments are skipped. Anything else is an error: ssh-keygen
    also knows wildcards, certificate authorities and options, and none of them may slip in here."""
    found: list[Signer] = []
    lines = raw.replace(b"\r\n", b"\n").split(b"\n")
    for number, content in enumerate(lines, 1):
        # a control character could end a line for one reader and not for another, and hide a key in a comment
        if re.search(rb"[^\t\x20-\x7e]", content):
            raise ReleaseError("signers", "line %d of the file with the release keys is damaged" % number)
        line = content.decode("ascii")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        words = line.split(None, 3)
        try:
            if words[0] != SIGNER_IDENTITY or words[1] != _KEY_TYPE.decode():
                raise ValueError
            blob = base64.b64decode(words[2], validate=True)
            kind, rest = _ssh_string(blob)
            key, rest = _ssh_string(rest)
            if kind != _KEY_TYPE or len(key) != 32 or rest or base64.b64encode(blob).decode() != words[2]:
                raise ValueError
        except (ValueError, IndexError):            # binascii.Error is a ValueError
            raise ReleaseError("signers", "line %d of the file with the release keys is not a key that "
                                          "can be used" % number) from None
        signer = Signer(words[2], fingerprint(blob))
        if signer in found:
            raise ReleaseError("signers", "the file with the release keys lists %s twice" % signer.fingerprint)
        found.append(signer)
    return tuple(found)


def signature_fingerprint(signature: bytes) -> str:
    """The fingerprint of the key a signature says it was made with. Not yet checked: it only chooses the
    key to check with, and the text of an error. Raises ValueError when this is no SSH signature."""
    match = _ARMOR_RE.fullmatch(signature)
    if not match:
        raise ValueError("no SSH signature")
    blob = base64.b64decode(b"".join(match.group(1).split()), validate=True)
    if blob[:10] != b"SSHSIG\x00\x00\x00\x01":
        raise ValueError("no SSH signature")
    key, _ = _ssh_string(blob[10:])
    return fingerprint(key)


def _signature_is_valid(raw: bytes, signature: bytes, signer: Signer, namespace: str) -> bool:
    """ssh-keygen decides. It is given one key only, and files that nobody else can write."""
    if not os.path.exists(SSH_KEYGEN):
        raise ReleaseError("no_tool", "%s is missing, so the signature of a release cannot be checked "
                                      "(package openssh-client)." % SSH_KEYGEN)
    try:
        with tempfile.TemporaryDirectory(prefix="cybertron-release-") as folder:
            signers_path, signature_path = os.path.join(folder, "signers"), os.path.join(folder, "signature")
            Path(signers_path).write_text("%s %s %s\n" % (SIGNER_IDENTITY, _KEY_TYPE.decode(), signer.key), "ascii")
            Path(signature_path).write_bytes(signature)
            done = subprocess.run(
                [SSH_KEYGEN, "-Y", "verify", "-f", signers_path, "-I", SIGNER_IDENTITY, "-n", namespace,
                 "-s", signature_path],
                input=raw, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
    except subprocess.TimeoutExpired:
        raise ReleaseError("no_tool", "%s did not finish." % SSH_KEYGEN) from None
    except OSError as exc:              # a full disk, for example
        raise ReleaseError("no_tool", "The signature of a release cannot be checked at the moment.", technical(exc)) from None
    return done.returncode == 0


def verify_signature(raw: bytes, signatures: list[bytes], signers: tuple[Signer, ...],
                     namespace: str = SIGNATURE_NAMESPACE) -> Signer:
    """The key that signed these exact bytes. One valid signature by one of the keys is enough. ``namespace``: what
    it was signed as. The team templates and the files for the computer have their own, so that no signature can be
    used for another thing; the texts of the errors here are about a release."""
    if not signers:
        raise ReleaseError("no_key", "No release key is installed, so releases cannot be checked.")
    unknown, invalid = [], False
    for signature in signatures:
        try:
            claimed = signature_fingerprint(signature)
        except ValueError:
            invalid = True
            continue
        signer = next((s for s in signers if s.fingerprint == claimed), None)
        if signer is None:
            unknown.append(claimed)
        elif _signature_is_valid(raw, signature, signer, namespace):
            return signer
        else:
            invalid = True
    if unknown and not invalid:
        # Only a claim: anybody can write any fingerprint there. Never offer it as the key to install.
        raise ReleaseError("unknown_key", "This release claims to be signed with a key that is not installed here (%s). "
                                          "It may be a forgery. Installed: %s."
                           % (", ".join(unknown), ", ".join(s.fingerprint for s in signers)))
    if not signatures:
        raise ReleaseError("signature", "This release is not signed.")
    raise ReleaseError("signature", "The signature of this release is not valid. If a release is being published "
                                    "right now, try again in a few minutes.")


# --- the manifest -----------------------------------------------------------------------------

class Manifest(NamedTuple):
    repo: str
    edition: str
    tag: str
    version: str
    commit: str
    released_at: datetime
    expires_at: datetime
    tarball_name: str
    tarball_size: int
    tarball_sha256: str
    unpacked_size: int      # bytes in all files of the tarball
    entries: int            # files and directories in it
    layout: int
    manual: bool            # not installable from the web
    manual_reason: str
    min_from: str           # the oldest version that may upgrade to this one directly
    min_updater: str        # the oldest updater that can install it
    launcher_min: dict[str, str]
    notes: str


def _expect(condition: object, message: str) -> None:
    if not condition:
        raise ReleaseError("manifest", message)


def _no_duplicates(pairs: list[tuple[str, object]]) -> dict:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("a name occurs twice")
    return found


def _no_number(text: str) -> object:
    raise ValueError("%s is not a whole number" % text[:40])


def _load_json(raw: bytes, what: str) -> dict:
    """Strict JSON: UTF-8, one object, no name twice, whole numbers only."""
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates, parse_float=_no_number,
                          parse_constant=_no_number)
    except (ValueError, RecursionError) as exc:
        raise ReleaseError("manifest", "%s cannot be read" % what, technical(exc)) from None
    _expect(isinstance(data, dict), "%s is not a JSON object" % what)
    return data


def _text(data: dict, name: str, limit: int, empty: bool = False, lines: bool = False) -> str:
    value = data.get(name)
    _expect(isinstance(value, str), "%s is missing or not a text" % name)
    _expect(len(value) <= limit, "%s is too long" % name)
    _expect(value or empty, "%s is empty" % name)
    allowed = "\n\t" if lines else ""
    # no control characters, and no halves of surrogate pairs, which cannot be stored or sent
    _expect(not any((ord(c) < 32 and c not in allowed) or 127 <= ord(c) < 160 or 0xD800 <= ord(c) < 0xE000
                    for c in value), "%s contains control characters" % name)
    return value


def _integer(data: dict, name: str, low: int, high: int) -> int:
    value = data.get(name)
    _expect(type(value) is int, "%s is missing or not a whole number" % name)       # True is an int too
    _expect(low <= value <= high, "%s is out of range" % name)
    return value


def _object(data: dict, name: str) -> dict:
    value = data.get(name)
    _expect(isinstance(value, dict), "%s is missing or not an object" % name)
    return value


def _version(data: dict, name: str) -> str:
    value = _text(data, name, 14)
    parse_version(value)
    return value


def tarball_name(edition: str, tag: str) -> str:
    return "cybertron-%s-%s.tar.gz" % (edition, tag)


def parse_manifest(raw: bytes) -> Manifest:
    """A manifest whose signature has been checked. Every field must be there and have the right form.
    Fields this version does not know are ignored; a release that needs an updater that knows them says so
    with ``min_updater``, and one with a different format has another ``schema``."""
    _expect(len(raw) <= MAX_MANIFEST, "the manifest is too large")
    data = _load_json(raw, "the manifest")
    if _integer(data, "schema", 1, 9999) != SCHEMA:
        raise ReleaseError("schema", "This release has a format that this version does not know. "
                                     "Upgrade by hand from a current folder.")
    repo, edition = _text(data, "repo", 140), _text(data, "edition", 20)
    _expect(_REPO_RE.fullmatch(repo), "repo is not a repository name")
    _expect(edition in EDITIONS, "edition is unknown")
    version, tag = _version(data, "version"), _text(data, "tag", 15)
    _expect(tag == "v" + version, "tag and version do not belong together")
    commit = _text(data, "commit", 40)
    _expect(_COMMIT_RE.fullmatch(commit), "commit is not a commit id")
    released_at, expires_at = (parse_time(_text(data, name, 20)) for name in ("released_at", "expires_at"))
    _expect(released_at < expires_at, "the release expires before it is released")

    tarball = _object(data, "tarball")
    name, sha256 = _text(tarball, "name", 80), _text(tarball, "sha256", 64)
    _expect(name == tarball_name(edition, tag), "the tarball has the wrong name")
    _expect(_SHA256_RE.fullmatch(sha256), "sha256 is not a SHA-256")
    manual = data.get("manual")
    _expect(isinstance(manual, bool), "manual is missing or not true or false")
    reason = _text(data, "manual_reason", MAX_REASON, empty=True)
    _expect(bool(reason) == manual, "manual_reason must be given for a manual release, and only for one")

    limits = {key: _version(data, key) for key in ("min_from", "min_updater")}
    launchers = _object(data, "launcher_min")
    launcher_min = {edition_: _version(launchers, edition_) for edition_ in EDITIONS}
    for key, value in list(limits.items()) + list(launcher_min.items()):
        _expect(parse_version(value) <= parse_version(version), "%s is newer than the release itself" % key)
    return Manifest(
        repo=repo, edition=edition, tag=tag, version=version, commit=commit, released_at=released_at,
        expires_at=expires_at, tarball_name=name, tarball_size=_integer(tarball, "size", 1, MAX_TARBALL),
        tarball_sha256=sha256, unpacked_size=_integer(tarball, "unpacked_size", 1, MAX_UNPACKED),
        entries=_integer(tarball, "entries", 1, MAX_ENTRIES), layout=_integer(data, "layout", 1, 9999),
        manual=manual, manual_reason=reason, launcher_min=launcher_min,
        notes=_text(data, "notes", MAX_NOTES, empty=True, lines=True), **limits)


def check_identity(manifest: Manifest, identity: Identity) -> None:
    if manifest.repo != identity.repo:
        raise ReleaseError("repo", "This release is from %s, but this grid is only updated from %s."
                           % (manifest.repo, identity.repo))
    if manifest.edition != identity.edition:
        raise ReleaseError("edition", "This release is the %s edition, but the %s edition is installed."
                           % (manifest.edition, identity.edition))


class Seen(NamedTuple):
    """The highest release this grid has accepted so far. Store a release here only after check_fresh: a
    release date far in the future would otherwise make every later release look expired."""
    version: str
    released_at: datetime


def check_fresh(manifest: Manifest, *, clock: datetime, installed_released_at: datetime | None = None,
                seen: Seen | None = None) -> None:
    """Somebody who controls the download, but not the key, can offer an old release that is still signed.
    ``clock`` is the time of this machine. For the expiry the latest of all known times counts, so a clock
    that was set back does not make an old release valid again."""
    if manifest.released_at > clock + MAX_AHEAD:
        raise ReleaseError("future", "The newest release is dated %s, which is in the future. Check the clock of "
                                     "the grid machine." % format_time(manifest.released_at))
    known = [clock, installed_released_at or clock, seen.released_at if seen else clock]
    if manifest.expires_at <= max(known):
        raise ReleaseError("expired", "Could not confirm the latest release. The newest one offered (%s) expired on "
                                      "%s." % (manifest.tag, format_time(manifest.expires_at)[:10]))
    if seen and parse_version(manifest.version) < parse_version(seen.version):
        raise ReleaseError("replay", "GitHub now offers %s, but this grid has already seen v%s."
                           % (manifest.tag, seen.version))


def check_upgrade(manifest: Manifest, *, installed: str, updater: str, layout: int) -> None:
    """Whether this release can be installed from the web over the version ``installed``. ``updater`` is the
    version of the installed updater, ``layout`` the content of /etc/cybertron/layout."""
    version, current = parse_version(manifest.version), parse_version(installed)
    if version == current:
        raise ReleaseError("current", "Version %s is already installed." % installed)
    if version < current:
        raise ReleaseError("older", "The installed version %s is newer than the newest release, %s."
                           % (installed, manifest.tag))
    if manifest.manual:
        raise ReleaseError("manual", "%s has to be installed by hand: %s" % (manifest.tag, manifest.manual_reason))
    if manifest.layout != layout:
        raise ReleaseError("layout", "%s uses another layout of the installation (%d, this grid has %d) and has to be "
                                     "installed by hand." % (manifest.tag, manifest.layout, layout))
    if current < parse_version(manifest.min_from):
        raise ReleaseError("min_from", "%s can be installed from version %s on, and this grid has %s. Upgrade by hand."
                           % (manifest.tag, manifest.min_from, installed))
    if parse_version(updater) < parse_version(manifest.min_updater):
        raise ReleaseError("min_updater", "%s needs updater %s or newer, and this grid has %s. Upgrade by hand, "
                                          "and renew the updater with it: provision.sh --replace-release-key, see "
                                          "Updating in the README." % (manifest.tag, manifest.min_updater, updater))


# --- download ---------------------------------------------------------------------------------

class _TimedSocket(ssl.SSLSocket):
    """Every wait ends at ``deadline`` at the latest. An ordinary timeout starts again with each byte, so a
    server that sends one now and then, also in the headers, could keep the caller waiting for hours."""

    deadline = 0.0

    def _limit(self) -> None:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("timed out")
        self.settimeout(min(left, SLOW_SECONDS))

    def recv_into(self, *args, **kwargs):
        self._limit()
        return super().recv_into(*args, **kwargs)

    def send(self, *args, **kwargs):
        self._limit()
        return super().send(*args, **kwargs)


def _tls_context() -> ssl.SSLContext:
    # Not create_default_context(): that one also obeys SSLKEYLOGFILE.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)       # checks the certificate and the host name
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    try:
        context.load_verify_locations(CA_FILE)              # load_default_certs() obeys SSL_CERT_FILE
    except OSError:                                         # also an SSLError: not a list of certificates
        raise ReleaseError("certificate", "%s is missing or damaged, so the download server cannot be checked (package "
                                          "ca-certificates)." % CA_FILE) from None
    context.sslsocket_class = _TimedSocket
    return context


def _dial(host: str, deadline: float) -> socket.socket:
    """A TCP connection to port 443. A name lookup has no limit of its own here, only the resolver's."""
    problem: OSError = TimeoutError("timed out")
    for family, kind, protocol, _, address in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM):
        left = deadline - time.monotonic()
        if left <= 0:
            break
        connection = socket.socket(family, kind, protocol)
        try:
            connection.settimeout(min(left, CONNECT_SECONDS))
            connection.connect(address)
            return connection
        except OSError as exc:
            connection.close()
            problem = exc
    raise problem


def _connect(host: str, deadline: float) -> ssl.SSLSocket:
    connection = _dial(host, deadline)
    try:
        connection.settimeout(max(0.001, min(deadline - time.monotonic(), CONNECT_SECONDS)))
        secure = _tls_context().wrap_socket(connection, server_hostname=host)
    except BaseException:
        connection.close()
        raise
    secure.deadline = deadline
    return secure


def _split_url(url: str) -> tuple[str, str]:
    """(host, path with query) of an address that may be contacted. HTTPS on port 443 of GitHub, nothing
    else, whether we made the address or a redirect did."""
    try:
        if not re.fullmatch(r"[\x21-\x7e]{1,8192}", url):
            raise ValueError
        parts = urlsplit(url)
        host = parts.hostname or ""
        allowed = (parts.scheme == "https" and parts.port in (None, 443) and "@" not in parts.netloc
                   and (host == HOST or _ASSET_HOST_RE.fullmatch(host)))
    except ValueError:
        allowed = None
    if not allowed:
        raise ReleaseError("redirect", "GitHub sent the download to an address that is not allowed.")
    return host, (parts.path or "/") + ("?" + parts.query if parts.query else "")


def _stream(url: str, limit: int, seconds: float) -> Iterator[bytes]:
    """The content behind ``url``, at most ``limit`` bytes, within ``seconds`` for everything. Close it
    (contextlib.closing) when not all of it is read. Proxy settings are ignored: http.client has none."""
    deadline = time.monotonic() + seconds
    try:
        for _ in range(MAX_REDIRECTS + 1):
            host, target = _split_url(url)
            connection = http.client.HTTPConnection(host, 443)
            response = None
            try:
                connection.sock = _connect(host, deadline)
                connection.request("GET", target, headers={
                    "Host": host, "User-Agent": USER_AGENT, "Accept": "*/*", "Accept-Encoding": "identity",
                    "Connection": "close"})
                response = connection.getresponse()
                if response.status in (301, 302, 303, 307, 308):
                    location = response.getheader("Location")
                    url = urljoin(url, location) if location else ""        # "" is refused
                    continue
                if response.status == 404:
                    raise ReleaseError("missing", "GitHub does not have this file.")
                if response.status != 200:
                    raise ReleaseError("network", "The update server cannot answer at the moment. Try again later.",
                                       "%s answered with status %d" % (host, response.status))
                if (response.getheader("Content-Encoding") or "identity").lower() != "identity":
                    raise ReleaseError("network", "The update server sent something that cannot be used. Try again later.",
                                       "%s sent a Content-Encoding that was not asked for" % host)
                yield from _body(response, limit)
                return
            finally:
                if response is not None:
                    response.close()
                connection.close()
    except TimeoutError as exc:
        raise ReleaseError("timeout", "The update server did not answer in time. Check the internet connection and try "
                                      "again.", technical(exc)) from None
    except ssl.SSLCertVerificationError as exc:
        why = ("Check the clock of the grid machine." if exc.verify_code in (9, 10) else        # not valid yet, expired
               "Something in this network, a sign-in page or a firewall for example, may have answered in its place.")
        raise ReleaseError("certificate", "The certificate of the update server could not be confirmed. " + why,
                           technical(exc)) from None
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise ReleaseError("network", "The update server could not be reached. Check the internet connection and try "
                                      "again.", technical(exc)) from None
    raise ReleaseError("redirect", "GitHub redirected the download too often.")


def _body(response: http.client.HTTPResponse, limit: int) -> Iterator[bytes]:
    too_large = ReleaseError("too_large", "The file on GitHub is larger than allowed.")
    if response.length is not None and response.length > limit:
        raise too_large
    received = recent = 0
    since = time.monotonic()
    while True:
        chunk = response.read1(_CHUNK)
        if not chunk:
            break
        received += len(chunk)
        recent += len(chunk)
        if received > limit:            # counted, whatever Content-Length said
            raise too_large
        now = time.monotonic()
        if now - since >= SLOW_SECONDS:
            if recent < SLOW_BYTES_PER_SECOND * (now - since):
                raise ReleaseError("timeout", "The download is too slow and was stopped.")
            since, recent = now, 0
        yield chunk
    if response.length:
        raise ReleaseError("network", "The connection to the update server ended too early. Check the internet connection "
                                      "and try again.", "%d bytes were still to come" % response.length)


def _small_file(url: str, limit: int) -> bytes:
    with contextlib.closing(_stream(url, limit, SMALL_SECONDS)) as stream:
        return b"".join(stream)


class Release(NamedTuple):
    """A manifest whose signature was valid, with what is needed to check it again."""
    manifest: Manifest
    raw: bytes
    signatures: list[bytes]
    signer: Signer


def open_release(raw: bytes, signatures: list[bytes], signers: tuple[Signer, ...], identity: Identity,
                 tag: str | None = None) -> Release:
    """Signature first, over the raw bytes; only then is the manifest parsed. ``tag``: the release that was
    asked for, which must be this one."""
    signer = verify_signature(raw, signatures, signers)
    manifest = parse_manifest(raw)
    check_identity(manifest, identity)
    if tag is not None and manifest.tag != tag:
        raise ReleaseError("tag", "The newest release is %s, not %s." % (manifest.tag, tag))
    return Release(manifest, raw, signatures, signer)


def download_manifest(identity: Identity) -> tuple[bytes, list[bytes]]:
    """(manifest, signatures) of the newest release on GitHub, not checked in any way: pass them to
    open_release."""
    base = "https://%s/%s/releases/latest/download/" % (HOST, identity.repo)
    try:
        raw = _small_file(base + MANIFEST, MAX_MANIFEST)
    except ReleaseError as exc:
        if exc.code == "missing":
            raise ReleaseError("none", "There is no release that can be installed from the web yet.") from None
        raise
    signatures = []
    for name in SIGNATURES:
        try:
            signatures.append(_small_file(base + name, MAX_SIGNATURE))
        except ReleaseError as exc:
            if exc.code != "missing":
                raise
    return raw, signatures


def fetch_latest(identity: Identity, signers: tuple[Signer, ...], tag: str | None = None) -> Release:
    """The newest release on GitHub. Without an installed key nothing is contacted."""
    if tag is not None:
        parse_tag(tag)
    if not signers:
        raise ReleaseError("no_key", "No release key is installed, so releases cannot be checked.")
    raw, signatures = download_manifest(identity)
    return open_release(raw, signatures, signers, identity, tag)


def download_tarball(manifest: Manifest, out: BinaryIO) -> None:
    """Write the tarball to ``out`` while counting and hashing it. After an error what was written so far
    must be thrown away. The address is made from the verified manifest only. extract checks the file again."""
    url = "https://%s/%s/releases/download/%s/%s" % (HOST, manifest.repo, manifest.tag, manifest.tarball_name)
    with contextlib.closing(_stream(url, manifest.tarball_size, TARBALL_SECONDS)) as stream:
        _check_tarball(stream, manifest, out.write)


def check_tarball(tarball: BinaryIO, manifest: Manifest) -> None:
    """Size and SHA-256 of a tarball that is already here, read from the current position."""
    _check_tarball(iter(lambda: tarball.read(_CHUNK), b""), manifest, None)


def _check_tarball(chunks: Iterator[bytes], manifest: Manifest, write: Callable | None) -> None:
    size, digest = 0, hashlib.sha256()
    for chunk in chunks:
        size += len(chunk)
        if size > manifest.tarball_size:
            break
        digest.update(chunk)
        if write is not None:
            write(chunk)
    if size != manifest.tarball_size:
        raise ReleaseError("tarball", "The release file does not have the signed size.")
    if digest.hexdigest() != manifest.tarball_sha256:
        raise ReleaseError("tarball", "The release file is not the one that was signed.")


# --- unpacking --------------------------------------------------------------------------------

class _Limited(io.RawIOBase):
    """Stops a stream that unpacks to more than it may."""

    def __init__(self, stream: BinaryIO, left: int):
        self._stream, self._left = stream, left

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        data = self._stream.read(min(size, self._left + 1) if size >= 0 else self._left + 1)
        self._left -= len(data)
        if self._left < 0:
            raise _archive_error("it unpacks to more than the manifest states")
        return data


def _archive_error(what: str, detail: str = "") -> ReleaseError:
    return ReleaseError("archive", "The release file is not acceptable: %s." % what, detail)


def measure(tarball: BinaryIO) -> tuple[int, int]:
    """(bytes in all files, number of entries) of a tarball we made ourselves."""
    with tarfile.open(fileobj=tarball, mode="r:gz") as archive:
        members = archive.getmembers()
    return sum(member.size for member in members if member.isreg()), len(members)


def _check_member(member: tarfile.TarInfo, top: str, seen: set[str]) -> None:
    name = member.name
    parts = name.split("/")
    if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE) or member.sparse is not None:
        raise _archive_error("it contains something other than files and folders")
    if (parts[0] != top or any(part in ("", ".", "..") for part in parts) or len(name) > 1024
            or not re.fullmatch(r"[^\x00-\x1f\x7f\\\ud800-\udfff]+", name)
            or any(len(part.encode("utf-8")) > 255 for part in parts)):
        raise _archive_error("it contains a path that is not allowed")
    if name in seen:
        raise _archive_error("it contains a path twice")
    if len(parts) > 1 and "/".join(parts[:-1]) not in seen:         # tarfile would make it, uncounted
        raise _archive_error("it contains a file without its folder")
    if member.size < 0 or (member.isdir() and member.size):
        raise _archive_error("it contains a size that is not possible")
    seen.add(name)


def extract(tarball: BinaryIO, manifest: Manifest, target: Path) -> Path:
    """Check the size and SHA-256 of the open file ``tarball``, which nobody else may be able to write to,
    then unpack it into ``target``, which must not exist yet. Returns the folder with the code. After an error
    nothing is left behind."""
    if not hasattr(tarfile, "data_filter"):
        raise ReleaseError("no_tool", "This Python cannot unpack a release safely; Python 3.12 is needed.")
    tarball.seek(0)
    check_tarball(tarball, manifest)
    tarball.seek(0)
    top = manifest.tarball_name[:-len(".tar.gz")]
    # names and headers: at most three blocks for a header with a long name, one to fill up the content
    limit = manifest.unpacked_size + 4 * 1024 * manifest.entries + 64 * 1024
    os.mkdir(target, 0o700)
    try:
        size, seen = 0, set()
        with gzip.GzipFile(fileobj=tarball, mode="rb") as plain, \
                tarfile.open(fileobj=_Limited(plain, limit), mode="r|", errorlevel=2) as archive:
            for member in archive:
                _check_member(member, top, seen)
                size += member.size
                if len(seen) > manifest.entries or size > manifest.unpacked_size:
                    raise _archive_error("it contains more than the manifest states")
                archive.extract(member, target, filter="data")
        if (len(seen), size) != (manifest.entries, manifest.unpacked_size):
            raise _archive_error("it contains less than the manifest states")
    except (tarfile.TarError, EOFError, zlib.error, gzip.BadGzipFile, ValueError, LookupError, ArithmeticError,
            RecursionError, FileExistsError, NotADirectoryError, IsADirectoryError) as exc:
        shutil.rmtree(target, ignore_errors=True)
        raise _archive_error("it is damaged", technical(exc)) from None
    except BaseException:               # also a full disk: the caller gets that error as it is
        shutil.rmtree(target, ignore_errors=True)
        raise
    return Path(target) / top


# --- the code in the tarball ------------------------------------------------------------------

VERSION_FILES = ("common/cybertron_common/__init__.py", "server/cybertron/__init__.py",
                 "programd/cybertron_programd/__init__.py")
IDENTITY_FILE = "vm/release.json"
SIGNERS_FILE = "vm/release-signers"
COMMIT_FILE = "vm/COMMIT"           # git writes the commit into it when it makes an archive
PROVISION_FILE = "vm/provision.sh"


class Tree(NamedTuple):
    version: str
    identity: Identity
    layout: int


def _only_match(pattern: str, text: str, name: str) -> str:
    found = re.findall(pattern, text, re.M)
    if len(found) != 1:
        raise ReleaseError("tree", "%s does not have the expected content." % name)
    return found[0]


def _read_text(read: Callable[[str], bytes], name: str) -> str:
    try:
        return read(name).decode("utf-8")
    except UnicodeDecodeError:
        raise ReleaseError("tree", "%s is damaged." % name) from None


def read_layout(read: Callable[[str], bytes]) -> int:
    return int(_only_match(r"^LAYOUT_VERSION=([0-9]{1,4})$", _read_text(read, PROVISION_FILE), PROVISION_FILE))


def describe_tree(read: Callable[[str], bytes]) -> Tree:
    """What a Cybertron folder says about itself. The files are read as text, never executed. ``read``
    returns the content of a file, given its path in the folder."""
    versions = {_only_match(r'^__version__ = "([^"\n]{0,40})"$', _read_text(read, name), name) for name in VERSION_FILES}
    for version in versions:
        parse_version(version)
    if len(versions) != 1:
        raise ReleaseError("tree", "The parts of this code have different versions: %s." % ", ".join(sorted(versions)))
    return Tree(versions.pop(), parse_identity(read(IDENTITY_FILE)), read_layout(read))


def folder_reader(root: Path, limit: int = 1024 * 1024) -> Callable[[str], bytes]:
    """``read`` for describe_tree: regular files below ``root``."""
    def read(name: str) -> bytes:
        try:
            descriptor = os.open(Path(root) / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with open(descriptor, "rb") as handle:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise OSError("no regular file")
                data = handle.read(limit + 1)
        except OSError:
            raise ReleaseError("tree", "%s is missing or cannot be read." % name) from None
        if len(data) > limit:
            raise ReleaseError("tree", "%s is too large." % name)
        return data
    return read


def check_tree(root: Path, manifest: Manifest) -> None:
    """The unpacked code is what the manifest says it is."""
    read = folder_reader(root)
    tree = describe_tree(read)
    commit = read(COMMIT_FILE).decode("ascii", "replace").strip()
    for what, found, expected in (("version", tree.version, manifest.version),
                                  ("repository", tree.identity.repo, manifest.repo),
                                  ("edition", tree.identity.edition, manifest.edition),
                                  ("layout", tree.layout, manifest.layout),
                                  ("commit", commit if _COMMIT_RE.fullmatch(commit) else "not filled in", manifest.commit)):
        if found != expected:
            raise ReleaseError("tree", "The %s in the release file is %s, but the manifest says %s."
                               % (what, found, expected))
