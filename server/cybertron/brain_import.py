"""Zip import into the brain (POST .../brain/import) and the per-program archive shelf.

An uploaded archive is hostile input. Nothing is ever written to disk under a path taken from
it: text entries become brain files through ``BrainStore.write`` under a name derived here, and
everything else is only counted. The functions in this module block (zip parsing, file I/O);
the API layer calls them in an executor thread.

    import_zip(store, program_id, zip_path, archive)  -> {"archive", "imported", "skipped"}
    archive_name(filename)                          -> sanitised "<name>.zip"
    keep_archive(data_dir, slug, tmp_path, name)    -> stored file name (never overwrites)
    list_archives / pending_archives / mark_delivered

Hard limits (``ImportRejected`` = HTTP 400, nothing is kept): the archive itself, the number of
entries, the size of any single entry and the total uncompressed size. Sizes are checked twice:
as declared in the central directory before anything is read, and as actually decompressed while
every entry is streamed through a byte counter.

Program-scoped archives are also kept under ``<data>/programs/<slug>/imports/`` so they can be handed to
the program (``~/brain-import/<name>.zip``); a ``<name>.zip.delivered`` marker next to an archive
records that it reached the program's home.
"""

from __future__ import annotations

import contextlib
import os
import re
import stat
import struct
import unicodedata
import zipfile
import zlib
from pathlib import Path

from .brain import IDENTITY, MAX_FILE_CHARS, MAX_FILES, MEMORY, BrainError, BrainExists, valid_name

MAX_ARCHIVE_BYTES = 50 * 1024 * 1024
MAX_ENTRIES = 2000
MAX_TOTAL_BYTES = 200 * 1024 * 1024
MAX_ENTRY_BYTES = 20 * 1024 * 1024
MAX_KEPT_ARCHIVES = 10
# The central directory of MAX_ENTRIES ordinary entries is far below this; a larger one is an
# archive built to make the parser allocate.
MAX_DIRECTORY_BYTES = MAX_ENTRIES * 1024
TEXT_SUFFIXES = (".md", ".markdown", ".mdown", ".txt")
STEM_CHARS = 77                     # + ".md" = 80 characters
IMPORTS_DIR = "imports"
PROGRAM_IMPORT_DIR = "~/brain-import"   # where a delivered archive lands in the program's home
DELIVERED_SUFFIX = ".delivered"
_CHUNK = 64 * 1024
_EOCD = struct.Struct("<4s4H2LH")
_Z64_LOCATOR = b"PK\x06\x07"
_Z64_LOCATOR_SIZE = 20
_SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_JUNK_NAMES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})


class ImportRejected(ValueError):
    """The upload is refused as a whole (not a zip, encrypted, over a hard limit, corrupt)."""


# -- names --------------------------------------------------------------------------------------
def _ascii(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")


def _clean_stem(text: str, limit: int = STEM_CHARS) -> str:
    text = re.sub(r"[^A-Za-z0-9._ -]+", "-", _ascii(text))
    text = re.sub(r"\.{2,}", ".", text)
    text = re.sub(r"-{2,}", "-", text)
    text = re.sub(r" {2,}", " ", text)
    return text.strip(" .-")[:limit].strip(" .-")


def brain_name_for(parts: list[str]) -> str:
    """Flat brain file name for an archive path: folders and stem joined with " - "."""
    *folders, leaf = parts
    stem = leaf
    lowered = leaf.lower()
    for suffix in TEXT_SUFFIXES:
        if lowered.endswith(suffix):
            stem = leaf[: -len(suffix)]
            break
    pieces = [p for p in (_clean_stem(x) for x in [*folders, stem]) if p]
    stem = _clean_stem(" - ".join(pieces)) or "file"
    name = stem + ".md"
    if name.lower() in (IDENTITY.lower(), MEMORY.lower()):
        # The live IDENTITY.md / MEMORY.md are never replaced by an archive.
        name = "Imported " + (IDENTITY if name.lower() == IDENTITY.lower() else MEMORY)
    return name


def unique_name(name: str, taken: set[str]) -> str:
    """``name``, or ``name`` with " 2", " 3", ... before ".md" when it is taken (compared without
    case: the data directory may be on a case-insensitive file system)."""
    if name.lower() not in taken:
        return name
    stem = name[:-3]
    for n in range(2, 100_000):
        suffix = " %d" % n
        candidate = stem[: STEM_CHARS - len(suffix)].rstrip(" .-") + suffix + ".md"
        if candidate.lower() not in taken:
            return candidate
    raise ImportRejected("Could not derive a free brain file name")


def archive_name(filename: object) -> str:
    """A safe file name ending in .zip for an uploaded archive (shell-friendly: no spaces)."""
    text = str(filename or "")
    text = text.replace("\\", "/").rsplit("/", 1)[-1]
    if text.lower().endswith(".zip"):
        text = text[:-4]
    text = re.sub(r"[^A-Za-z0-9._-]+", "-", _ascii(text))
    text = re.sub(r"\.{2,}", ".", text)
    text = re.sub(r"-{2,}", "-", text).strip(".-_")[:60].strip(".-_")
    return (text or "brain") + ".zip"


def _show(text: str) -> str:
    """An archive path as it is reported back: printable, bounded."""
    return "".join(c if c.isprintable() else "?" for c in text)[:300]


# -- reading the archive ----------------------------------------------------------------------
def _precheck(path: Path) -> None:
    """Refuse what must not even reach the zip parser: wrong size, no zip signature, an
    oversized or zip64 central directory.

    ``zipfile`` looks for a Zip64 locator in the 20 bytes right before the end record and, when
    it finds one, takes the entry count and the directory size from the Zip64 record instead of
    the classic fields checked here. Such an archive is refused, and the directory the classic
    record describes must lie inside the file before that record."""
    size = path.stat().st_size
    if size > MAX_ARCHIVE_BYTES:
        raise ImportRejected("The archive is larger than %d MB" % (MAX_ARCHIVE_BYTES // (1024 * 1024)))
    with open(path, "rb") as fh:
        head = fh.read(4)
        if head not in (b"PK\x03\x04", b"PK\x05\x06"):
            raise ImportRejected("Not a zip archive")
        tail_len = min(size, _EOCD.size + 65535)
        fh.seek(size - tail_len)
        tail = fh.read(tail_len)
    at = tail.rfind(b"PK\x05\x06")
    if at < 0 or len(tail) - at < _EOCD.size:
        raise ImportRejected("Not a zip archive (no end-of-archive record)")
    if at >= _Z64_LOCATOR_SIZE and tail[at - _Z64_LOCATOR_SIZE:at - _Z64_LOCATOR_SIZE + 4] == _Z64_LOCATOR:
        raise ImportRejected("Zip64 archives are not supported")
    _, disk, cd_disk, here, total, cd_size, cd_offset, _ = _EOCD.unpack_from(tail, at)
    if disk or cd_disk:
        raise ImportRejected("Multi-part zip archives are not supported")
    if 0xFFFF in (here, total) or 0xFFFFFFFF in (cd_size, cd_offset):
        raise ImportRejected("Zip64 archives are not supported")
    if total > MAX_ENTRIES or here > MAX_ENTRIES or cd_size > MAX_DIRECTORY_BYTES:
        raise ImportRejected("The archive has too many entries (max %d)" % MAX_ENTRIES)
    if cd_offset + cd_size > size - tail_len + at:
        raise ImportRejected("The archive is damaged or not a valid zip file")


def _entry_problem(info: zipfile.ZipInfo) -> tuple[list[str] | None, str | None]:
    """(path parts, None) for an entry that may be read, (None, reason) for one to skip and
    report, (None, None) for one to skip silently (directories, macOS/Windows clutter)."""
    # Windows tools (PowerShell's Compress-Archive among them) write "\" between folders. It is
    # read as a separator, and every check below then runs on the result; nothing is ever written
    # under a path from the archive.
    raw = info.orig_filename.replace("\\", "/")
    if raw.endswith("/"):
        return None, None
    kind = stat.S_IFMT(info.external_attr >> 16)
    if kind == stat.S_IFLNK:
        return None, "symbolic link"
    if kind == stat.S_IFDIR:
        return None, None
    if kind not in (0, stat.S_IFREG):
        return None, "not a regular file"
    if "\x00" in raw:
        return None, "unsafe path"
    if raw.startswith("/") or _DRIVE_RE.match(raw):
        return None, "absolute path"
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None, "unsafe path"
    if parts[0] == "__MACOSX" or parts[-1].lower() in _JUNK_NAMES or parts[-1].startswith("._"):
        return None, None
    if any(p.startswith(".") for p in parts):
        return None, "hidden file"
    return parts, None


def _read_entry(zf: zipfile.ZipFile, info: zipfile.ZipInfo, keep: bool, budget: list[int]) -> bytes | None:
    """Stream one entry through the byte counters. Returns its bytes when ``keep`` (else None).
    ``budget[0]`` is what is left of the total uncompressed allowance."""
    limit = min(info.file_size, MAX_ENTRY_BYTES)
    seen = 0
    chunks: list[bytes] = []
    with zf.open(info, "r") as src:
        while True:
            chunk = src.read(_CHUNK)
            if not chunk:
                break
            seen += len(chunk)
            budget[0] -= len(chunk)
            if seen > limit:
                raise ImportRejected("An entry is larger than the archive declares")
            if budget[0] < 0:
                raise ImportRejected(
                    "The archive unpacks to more than %d MB" % (MAX_TOTAL_BYTES // (1024 * 1024)))
            if keep:
                chunks.append(chunk)
    return b"".join(chunks) if keep else None


def _decode(data: bytes) -> tuple[str | None, str | None]:
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, "not UTF-8 text"
    if "\x00" in text:
        return None, "not text"
    if len(text) > MAX_FILE_CHARS:
        return None, "too large (max %d characters)" % MAX_FILE_CHARS
    if not text.strip():
        return None, "empty file"
    return text, None


def import_zip(store, program_id, zip_path: str | os.PathLike, archive: str) -> dict:
    """Import the text entries of the archive at ``zip_path`` into the brain scope ``program_id``
    (0/None = shared). Existing files are never overwritten. Raises ``ImportRejected`` (and
    removes whatever this call had already imported) when the archive breaks a hard limit."""
    path = Path(zip_path)
    _precheck(path)
    imported: list[dict] = []
    skipped: list[dict] = []
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ENTRIES:
                raise ImportRejected("The archive has too many entries (max %d)" % MAX_ENTRIES)
            if any(info.flag_bits & 0x1 for info in infos):
                raise ImportRejected("Encrypted (password-protected) archives are not supported")
            files = [info for info in infos if not info.orig_filename.endswith(("/", "\\"))]
            if any(info.file_size > MAX_ENTRY_BYTES for info in files):
                raise ImportRejected(
                    "An entry is larger than %d MB" % (MAX_ENTRY_BYTES // (1024 * 1024)))
            if sum(info.file_size for info in files) > MAX_TOTAL_BYTES:
                raise ImportRejected(
                    "The archive unpacks to more than %d MB" % (MAX_TOTAL_BYTES // (1024 * 1024)))

            usable: list[tuple[zipfile.ZipInfo, list[str]]] = []
            unread: list[zipfile.ZipInfo] = []
            for info in files:
                parts, reason = _entry_problem(info)
                if parts is None:
                    unread.append(info)
                    if reason:
                        skipped.append({"source": _show(info.orig_filename), "reason": reason})
                else:
                    usable.append((info, parts))
            # One folder wrapping everything ("export/...") says nothing about a file: drop it.
            if usable and all(len(parts) > 1 for _, parts in usable) and len({parts[0] for _, parts in usable}) == 1:
                usable = [(info, parts[1:]) for info, parts in usable]

            existing = store.list(program_id)
            taken = {f["name"].lower() for f in existing} | {IDENTITY.lower(), MEMORY.lower()}
            room = MAX_FILES - len(existing)
            budget = [MAX_TOTAL_BYTES]
            for info in unread:
                with contextlib.suppress(NotImplementedError):      # a compression we cannot read
                    _read_entry(zf, info, False, budget)
            for info, parts in usable:
                source = _show(info.orig_filename)
                is_text = parts[-1].lower().endswith(TEXT_SUFFIXES)
                # A text file can never use more bytes than 4 per character (+ BOM).
                fits = info.file_size <= MAX_FILE_CHARS * 4 + 3
                try:
                    data = _read_entry(zf, info, is_text and fits and room > 0, budget)
                except NotImplementedError:
                    skipped.append({"source": source, "reason": "unsupported compression"})
                    continue
                if not is_text:
                    skipped.append({"source": source, "reason": "not a markdown or text file"})
                    continue
                if not fits:
                    skipped.append({"source": source, "reason": "too large (max %d characters)" % MAX_FILE_CHARS})
                    continue
                if room <= 0:
                    skipped.append({"source": source, "reason": "the brain is full (max %d files)" % MAX_FILES})
                    continue
                text, reason = _decode(data or b"")
                if text is None:
                    skipped.append({"source": source, "reason": reason})
                    continue
                wanted = brain_name_for(parts)
                if not valid_name(wanted):      # cannot happen; never hand the store a bad name
                    skipped.append({"source": source, "reason": "no usable file name"})
                    continue
                name = entry = None
                try:
                    # ``taken`` is a snapshot: somebody else may create the same name while this
                    # runs. The store refuses to replace a file (create_only), so a name that
                    # appeared meanwhile is taken too and the next free one is tried; everything
                    # in ``imported`` is therefore a file this call created.
                    for _ in range(50):
                        name = unique_name(wanted, taken)
                        try:
                            entry = store.write(program_id, name, text, create_only=True)
                            break
                        except BrainExists:
                            taken.add(name.lower())
                    if entry is None:
                        skipped.append({"source": source, "reason": "no free file name"})
                        continue
                    if entry.get("mode") != "reference" or not entry.get("enabled", True):
                        store.set_meta(program_id, name, mode="reference", enabled=True)
                except BrainError as exc:
                    if entry is not None:       # created, but could not be made a reference file
                        with contextlib.suppress(Exception):
                            store.delete(program_id, name)
                    skipped.append({"source": source, "reason": str(exc)})
                    continue
                taken.add(name.lower())
                room -= 1
                imported.append({"name": name, "source": source, "chars": len(text)})
    except (ImportRejected, zipfile.BadZipFile, zlib.error, EOFError, OSError, RuntimeError, ValueError,
            NotImplementedError) as exc:
        for item in imported:
            with contextlib.suppress(Exception):
                store.delete(program_id, item["name"])
        if isinstance(exc, ImportRejected):
            raise
        if isinstance(exc, RuntimeError) and "password" in str(exc).lower():
            raise ImportRejected("Encrypted (password-protected) archives are not supported") from None
        raise ImportRejected("The archive is damaged or not a valid zip file") from None
    return {"archive": archive, "imported": imported, "skipped": skipped}


# -- the per-program shelf of original archives -----------------------------------------------------
def imports_dir(data_dir: str | os.PathLike, slug: str) -> Path:
    if not _SLUG_RE.match(slug or ""):
        raise ValueError("invalid program slug")
    return Path(data_dir) / "programs" / slug / IMPORTS_DIR


def list_archives(data_dir: str | os.PathLike, slug: str) -> list[Path]:
    """Kept archives of a program, oldest first."""
    try:
        directory = imports_dir(data_dir, slug)
        found = [Path(e.path) for e in os.scandir(directory)
                 if e.is_file(follow_symlinks=False) and e.name.endswith(".zip") and not e.name.startswith(".")]
    except (OSError, ValueError):
        return []

    def age(p: Path):
        try:
            return (p.stat().st_mtime_ns, p.name)
        except OSError:
            return (0, p.name)

    return sorted(found, key=age)


def _marker(path: Path) -> Path:
    return path.with_name(path.name + DELIVERED_SUFFIX)


def is_delivered(path: Path) -> bool:
    return _marker(path).exists()


def mark_delivered(path: Path) -> None:
    with contextlib.suppress(OSError):
        _marker(path).write_bytes(b"")


def pending_archives(data_dir: str | os.PathLike, slug: str) -> list[Path]:
    return [p for p in list_archives(data_dir, slug) if not is_delivered(p)]


def keep_archive(data_dir: str | os.PathLike, slug: str, tmp_path: str | os.PathLike, name: str) -> str:
    """Move the uploaded file onto the program's shelf under a free name based on ``name`` (already
    sanitised by ``archive_name``); drop the oldest archives beyond MAX_KEPT_ARCHIVES."""
    directory = imports_dir(data_dir, slug)
    directory.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(directory, 0o750)
    name = archive_name(name)
    taken = {e.name.lower() for e in os.scandir(directory)}
    final = name
    for n in range(2, 10_000):
        if final.lower() not in taken:
            break
        final = "%s-%d.zip" % (name[:-4], n)
    target = directory / final
    os.replace(tmp_path, target)
    with contextlib.suppress(OSError):
        os.chmod(target, 0o640)
    kept = list_archives(data_dir, slug)
    for old in kept[: max(0, len(kept) - MAX_KEPT_ARCHIVES)]:
        if old == target:
            continue
        for victim in (old, _marker(old)):
            with contextlib.suppress(OSError):
                victim.unlink()
    return final
