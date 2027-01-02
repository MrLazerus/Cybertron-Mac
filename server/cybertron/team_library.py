"""The library of ready-made teams: which teams and roles there are, and their instruction files.

    library = team_library.load()               checked once, then kept in memory
    library.problem                             None, or why no team is offered (a text for the user)
    library.signature                           {"state", "text", "fingerprint"}; state: signed, unsigned,
                                                unverified or bad
    library.version, .groups, .teams, .common   as in index.json; teams is a dict by id
    library.text(path), library.sha(path)       one file
    library.files_of("sales", "small", "checker")

The files are in ``team_library_files/``. ``index.json`` there names every one of them with its size and SHA-256,
and the owner of the release key signs the index (``index.json.sig``, and ``.sig2`` while the key is being
changed). scripts/make_templates.py writes the index; docs/RELEASING.md says when to sign it.

All or nothing: when one file is missing or is not the one in the index, no team is offered. The texts are read
once and served from memory, so what a program gets is what was checked. Line ends do not count: a checkout on
Windows can have others, so everything is compared and verified with CRLF turned into LF.

``load`` reads files and runs ssh-keygen: call it in a thread. No database and no web server in here:
make_templates.py and make_release.py use the same code.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import threading
import time
from pathlib import Path
from typing import Callable

from cybertron_common import release

SCHEMA = 1
NAMESPACE = "cybertron-templates"       # not the one of releases: neither signature counts for the other
INDEX = "index.json"
SIGNATURES = (INDEX + ".sig", INDEX + ".sig2")      # one valid signature is enough
VARIANTS = ("large", "small")

CODE = Path(__file__).resolve().parents[2]          # the checkout, or /opt/cybertron
FOLDER = Path(__file__).resolve().parent / "team_library_files"

MAX_INDEX = 1024 * 1024
MAX_FILE = 64 * 1024
MAX_FILES = 500
MAX_NAME = 60                           # of a program, and so of everything a name is made from
MAX_SUMMARY = 200
RETRY_SECONDS = 60                      # a problem can pass (a full disk): look again after this time

_ID_RE = re.compile(r"[a-z][a-z0-9-]{0,39}")
_PATH_RE = re.compile(r"(?:[a-z][a-z0-9-]{0,39}/)?[a-z][a-z0-9-]{0,59}(?:\.large|\.small)?\.md")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")

UNSIGNED = "This copy of the team templates is not signed yet. It was only checked for damage."
UNVERIFIED = ("The signature of the team templates cannot be checked at the moment, because ssh-keygen is missing or does "
              "not work here. They were only checked for damage.")
SIGNED = "The team templates are signed by Cybertron and unchanged."
BAD = {
    "missing": "The team templates of this release are not signed, but every release has a signature.",
    "unknown_key": "The team templates are signed with a key that does not belong to Cybertron.",
    "no_key": "The team templates are signed, but no Cybertron key is installed to check them with.",
    "signature": "The signature of the team templates is not valid: they were changed after they were signed.",
}
REPAIR = " No team can be made from them. Install or upgrade Cybertron again to repair them."


class LibraryError(ValueError):
    """A library that is not used, or a file that is not in it."""


def lf(raw: bytes) -> bytes:
    return raw.replace(b"\r\n", b"\n")


def folder_reader(root: Path) -> Callable[[str], bytes]:
    """``read`` for open_library: a regular file below ``root``, never through a link."""
    def read(name: str) -> bytes:
        path = Path(root)
        for part in name.split("/"):
            path = path / part
            if path.is_symlink():
                raise OSError("%s is a link" % name)
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)     # a pipe must not hold us up
        with open(handle, "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise OSError("%s is not a file" % name)
            return file.read(MAX_INDEX + 1)
    return read


# --- the index --------------------------------------------------------------------------------

def _expect(condition: object, message: str) -> None:
    if not condition:
        raise LibraryError(message)


def _no_duplicates(pairs: list[tuple[str, object]]) -> dict:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("a name occurs twice")
    return found


def _object(value: object, names: str, what: str) -> dict:
    """An object with exactly these fields: the index comes with the code that reads it."""
    _expect(isinstance(value, dict) and set(value) == set(names.split()), "%s does not have the right fields" % what)
    return value


def _list(value: object, what: str) -> list:
    _expect(isinstance(value, list) and value, "%s is not a list, or is empty" % what)
    return value


def _text(value: object, limit: int, what: str) -> str:
    _expect(isinstance(value, str) and 0 < len(value) <= limit and value == value.strip() and value.isprintable(),
            "%s is not a text of up to %d characters" % (what, limit))
    return value


def _id(value: object, known, what: str) -> str:
    _expect(isinstance(value, str) and _ID_RE.fullmatch(value), "%s has no valid id" % what)
    _expect(value not in known, "%s %s is there twice" % (what, value))
    return value


def _parse(raw: bytes) -> dict:
    """The index, with every path in it checked. Raises LibraryError."""
    _expect(len(raw) <= MAX_INDEX, "the index is too large")
    try:
        data = json.loads(raw.decode("ascii"), object_pairs_hook=_no_duplicates)
    except (ValueError, RecursionError) as exc:
        raise LibraryError("the index cannot be read (%s)" % release.technical(exc)) from None
    _object(data, "schema version groups teams common files", "the index")
    _expect(type(data["schema"]) is int and data["schema"] == SCHEMA, "the index has an unknown format")
    _expect(type(data["version"]) is int and 1 <= data["version"] <= 9999, "the index has no valid version")

    files, used = data["files"], set()
    _expect(isinstance(files, dict) and 0 < len(files) <= MAX_FILES, "the index has no valid list of files")
    for path, entry in files.items():
        _expect(_PATH_RE.fullmatch(path), "%r is not a valid path" % path[:100])
        _object(entry, "sha256 size", path)
        _expect(isinstance(entry["sha256"], str) and _SHA256_RE.fullmatch(entry["sha256"]), "%s has no SHA-256" % path)
        _expect(type(entry["size"]) is int and 0 < entry["size"] <= MAX_FILE, "%s has no valid size" % path)

    def use(path: object, folder: str) -> None:
        _expect(isinstance(path, str) and path in files, "%r is not in the list of files" % (path,))
        _expect(path.startswith(folder + "/"), "%s is not in the folder %s" % (path, folder))
        used.add(path)

    for variant in VARIANTS:
        use(_object(data["common"], "large small", "common")[variant], "common")
    groups, teams = set(), set()
    for group in _list(data["groups"], "groups"):
        _object(group, "id label", "a group")
        groups.add(_id(group["id"], groups, "group"))
        _text(group["label"], MAX_NAME, "the label of a group")
    for team in _list(data["teams"], "teams"):
        _object(team, "id name short icon group description internet code_tab sample_request rules roles", "a team")
        name = _id(team["id"], teams, "team")
        teams.add(name)
        for field, limit in (("name", MAX_NAME), ("short", 20), ("icon", 20), ("description", 300), ("sample_request", 4000)):
            _text(team[field], limit, "%s of %s" % (field, name))
        _expect(isinstance(team["group"], str) and team["group"] in groups, "%s is in no group" % name)
        for flag in ("internet", "code_tab"):
            _expect(isinstance(team[flag], bool), "%s of %s is not true or false" % (flag, name))
        for variant in VARIANTS:
            use(_object(team["rules"], "large small", "the rules of %s" % name)[variant], name)
        roles = set()
        for role in _list(team["roles"], "the roles of %s" % name):
            _object(role, "id title summary lead checker optional vision checks_in_small large small", "a role of %s" % name)
            roles.add(_id(role["id"], roles, "role"))
            _text(role["title"], MAX_NAME, "the title of a role")
            _text(role["summary"], MAX_SUMMARY, "the summary of %s" % role["id"])
            for flag in ("lead", "checker", "optional", "vision", "checks_in_small"):
                _expect(isinstance(role[flag], bool), "%s of %s is not true or false" % (flag, role["id"]))
            use(role["large"], name)
            if role["small"] is not None:
                use(role["small"], name)
            _text(program_name(team, role), MAX_NAME, "the name of a program")
        leads = [role for role in team["roles"] if role["lead"]]
        _expect(len(leads) == 1 and leads[0]["small"] and not leads[0]["optional"], "%s does not have one lead" % name)
        for variant in VARIANTS:
            _expect(any(role["checker"] or (variant == "small" and role["checks_in_small"])
                        for role in team["roles"] if role[variant]), "nobody checks the work of %s (%s)" % (name, variant))
    # the catalog is for people who read the folder; nothing in the product shows it
    left = sorted(set(files) - used - {"catalog.md"})
    _expect(not left, "%s belongs to no team" % ", ".join(left[:3]))
    return data


def program_name(team: dict, role: dict) -> str:
    """"Software QA Tester", but "Sales Lead" and not "Sales Sales Lead"."""
    short, title = team["short"], role["title"]
    first = title.split()[0].lower()
    if first.rstrip("s") == short.lower().rstrip("s"):      # also "Vendors" and "Vendor Researcher"
        return title
    return "%s %s" % (short, title)


# --- the library ------------------------------------------------------------------------------

class Library:
    def __init__(self, signature: dict, data: dict | None = None, texts: dict[str, str] | None = None, problem: str | None = None,
                 detail: str = ""):
        data = data or {}
        self.signature = signature
        self.problem = problem
        self.detail = detail            # for a log: which file, and what is wrong with it
        self.version: int = data.get("version", 0)
        self.groups: list[dict] = data.get("groups", [])
        self.teams: dict[str, dict] = {team["id"]: team for team in data.get("teams", [])}
        self.common: dict[str, str] = data.get("common", {})
        self._files: dict[str, dict] = data.get("files", {})
        self._texts = texts or {}

    def text(self, path: str) -> str:
        """The shipped text of a file, with LF line ends."""
        if path not in self._texts:
            raise LibraryError("There is no such file in the team templates.")
        return self._texts[path]

    def sha(self, path: str) -> str:
        self.text(path)
        return self._files[path]["sha256"]

    def files_of(self, team_id: str, variant: str, role_id: str | None = None) -> list[dict]:
        """The files of a team in one version, as {"path", "kind", "role", "title"}; ``role`` is None for a file that
        is not about one role. With ``role_id``: only what a program with this role gets, its own file first."""
        team = self.teams.get(team_id)
        if team is None or variant not in VARIANTS:
            raise LibraryError("There is no such team.")
        roles = [role for role in team["roles"] if role[variant] and role_id in (None, role["id"])]
        if not roles:
            raise LibraryError("There is no such role in this team.")
        found = [{"path": role[variant], "kind": "role", "role": role["id"], "title": role["title"]} for role in roles]
        found.append({"path": team["rules"][variant], "kind": "team", "role": None, "title": "Rules of the team"})
        found.append({"path": self.common[variant], "kind": "common", "role": None, "title": "Rules for every team"})
        return found


def _signature(raw: bytes, read: Callable[[str], bytes], signers: tuple[release.Signer, ...], official: bool) -> dict:
    found = []
    for name in SIGNATURES:
        try:
            signature = lf(read(name))
        except FileNotFoundError:
            continue
        except OSError:                 # there is one, but not one that can be used
            signature = b""
        found.append(signature if len(signature) <= release.MAX_SIGNATURE else b"")
    if not found:
        if official:
            return {"state": "bad", "text": BAD["missing"], "fingerprint": None}
        return {"state": "unsigned", "text": UNSIGNED, "fingerprint": None}
    try:
        signer = release.verify_signature(raw, found, signers, namespace=NAMESPACE)
    except release.ReleaseError as exc:
        if exc.code == "no_tool":
            return {"state": "unverified", "text": UNVERIFIED, "fingerprint": None}
        return {"state": "bad", "text": BAD.get(exc.code, BAD["signature"]), "fingerprint": None}
    return {"state": "signed", "text": SIGNED, "fingerprint": signer.fingerprint}


def open_library(read: Callable[[str], bytes], signers: tuple[release.Signer, ...], official: bool) -> Library:
    """Check a library. ``read`` returns a file by its path in the library's folder, and raises FileNotFoundError or
    another OSError. ``official``: it belongs to a release, so it must have a signature."""
    try:
        raw = lf(read(INDEX))
    except OSError as exc:
        text = "The team templates are missing or cannot be read."
        return Library({"state": "bad", "text": text, "fingerprint": None}, problem=text + REPAIR,
                       detail="%s: %s" % (INDEX, release.technical(exc)))
    signature = _signature(raw, read, signers, official)
    if signature["state"] == "bad":     # before anything in the index is looked at
        return Library(signature, problem=signature["text"] + REPAIR)
    try:
        data, texts = _parse(raw), {}
        for path, entry in data["files"].items():
            try:
                content = lf(read(path))
            except OSError as exc:
                raise LibraryError("%s is missing or cannot be read (%s)" % (path, release.technical(exc))) from None
            _expect(len(content) == entry["size"] and hashlib.sha256(content).hexdigest() == entry["sha256"],
                    "%s is not the file in the index" % path)
            try:
                texts[path] = content.decode("utf-8")
            except UnicodeDecodeError:
                raise LibraryError("%s is not UTF-8 text" % path) from None
    except LibraryError as exc:
        text = "The team templates are damaged: a file is missing or was changed."
        return Library({"state": "bad", "text": text, "fingerprint": None}, problem=text + REPAIR, detail=str(exc))
    return Library(signature, data, texts)


def installed_signers(code: Path = CODE) -> tuple[release.Signer, ...]:
    """The keys that came with this code. Empty when the file is missing or damaged: then no signature counts."""
    try:
        return release.parse_signers((code / release.SIGNERS_FILE).read_bytes())
    except (OSError, release.ReleaseError):
        return ()


def installed_from_release(code: Path = CODE) -> bool:
    """Whether this code was installed from a release: only then does its record have a release date."""
    try:
        release.parse_time(json.loads((code / "VERSION.json").read_bytes().decode("utf-8"))["released_at"])
    except (OSError, ValueError, RecursionError, KeyError, TypeError, release.ReleaseError):
        return False
    return True


_lock = threading.Lock()
_loaded: dict[tuple, tuple[Library, float]] = {}


def load(root: Path | None = None, signers: tuple[release.Signer, ...] | None = None, official: bool | None = None) -> Library:
    """The library in ``root``, checked with ``signers``. Without arguments: the one that is installed. It is kept
    until the server stops; only one with a problem, or one whose signature could not be checked, is looked at again."""
    key = (str(root or FOLDER), signers, official)
    with _lock:
        kept = _loaded.get(key)
        if kept and time.monotonic() < kept[1]:
            return kept[0]
        library = open_library(folder_reader(Path(root or FOLDER)), installed_signers() if signers is None else signers,
                               installed_from_release() if official is None else official)
        passing = library.problem or library.signature["state"] == "unverified"
        _loaded[key] = library, (time.monotonic() + RETRY_SECONDS if passing else float("inf"))
        return library
