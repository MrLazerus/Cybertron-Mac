"""The coding agent's hands on a simulated grid (CYBERTRON_FAKE=1): files in memory, and nothing is ever run.

It answers like ``programd/cybertron_programd/code.py``. Commands: ``echo TEXT`` prints the text, ``echo TEXT > FILE``
writes it, everything else only says that it was simulated."""

from __future__ import annotations

import fnmatch
import hashlib
import posixpath
import re
from typing import Any

from cybertron_common.code_paths import private

MAX_RESULTS = 200


def _error(text: str) -> dict:
    return {"ok": False, "text": text, "meta": {}, "changes": []}


def run(backend: Any, slug: str, op: str, args: dict) -> dict:
    files, dirs = backend._tree(slug)
    home = backend.home(slug)
    folder = backend.resolve(slug, args.get("folder"))
    changes: list[dict] = []

    def done(text: str, **meta: Any) -> dict:
        return {"ok": True, "text": text, "meta": meta, "changes": changes}

    def rel(path: str, base: str = home) -> str:
        return posixpath.relpath(path, base)

    def put(path: str, text: str) -> None:
        old = files.get(path)
        backend.put(slug, path, text.encode("utf-8"))
        changes.append({"path": rel(path), "before": old[0].decode("utf-8", "replace") if old else None, "after": text,
                        "existed": old is not None, "exists": True})

    def below(base: str) -> list[str]:
        refused = args.get("read_rules") or []

        def hidden(path: str) -> bool:
            if args.get("private") is not True and private(rel(path)):
                return True
            out = False
            for pattern, deny in refused:
                if any(fnmatch.fnmatchcase(form, pattern) for form in (rel(path), rel(path, folder))):
                    out = deny
            return out
        return [f for f in sorted(files) if (f == base or f.startswith(base.rstrip("/") + "/")) and not hidden(f)]

    path = backend.resolve(slug, args.get("path"), default_dir=folder)
    if (path + "/").startswith(home + "/") is False or (folder + "/").startswith(home + "/") is False:
        return _error("path is outside the program's home directory")
    if op == "probe":
        return done("", offline=True)
    if op == "folder":
        if folder in files:
            return _error(f"{folder} is a file, not a folder")
        backend._mkdirs(slug, folder)
        return done(rel(folder), path=rel(folder), home=home)
    if op == "where":
        return done("", path=rel(path), exists=path in files or path in dirs, folder=rel(folder))
    if op == "later":
        return done("", later=[], later_partial=False, watch="simulated")
    if op == "save":
        now = hashlib.sha256(files[path][0]).hexdigest() if path in files else None
        if now != args.get("version"):
            return {**_error("The file has changed since it was opened."), "meta": {"conflict": True, "version": now}}
        put(path, str(args.get("content") or ""))
        changes.clear()
        return done("", version=hashlib.sha256(files[path][0]).hexdigest())
    if op == "list":
        if path not in dirs:
            return _error(f"{rel(path)} is not a folder")
        names = [e["name"] + ("/" if e["type"] == "dir" else "") for e in backend.listing(slug, path)["entries"]]
        return done("\n".join(names) or "(empty folder)")
    if op == "glob":
        pattern = str(args.get("pattern") or "")
        forms = {pattern, pattern.replace("**/", "")}
        found = [rel(f, folder) for f in below(path) if any(
            fnmatch.fnmatchcase(rel(f, path), p) or ("/" not in p and fnmatch.fnmatchcase(posixpath.basename(f), p)) for p in forms)]
        return done("\n".join(found[:MAX_RESULTS]) or "No files match.")
    if op == "grep":
        try:
            pattern = re.compile(str(args.get("pattern") or ""))
        except re.error:
            return _error("grep did not accept this. Check the pattern (extended regular expression) and the path.")
        lines = [f"{rel(f, folder)}:{n}:{line}" for f in below(path)
                 for n, line in enumerate(files[f][0].decode("utf-8", "replace").splitlines(), 1) if pattern.search(line)]
        return done("\n".join(lines[:MAX_RESULTS]) or "No matches.")
    if op == "exec":
        command = str(args.get("command") or "")
        wrote = re.fullmatch(r"echo (.*?)\s*>\s*(\S+)", command.strip())
        said = re.fullmatch(r"echo (.*)", command.strip())
        out = "(simulated: nothing was run)"
        if wrote:
            put(backend.resolve(slug, wrote[2], default_dir=folder), wrote[1].strip("'\"") + "\n")
            out = "(no output)"
        elif said:
            out = said[1].strip("'\"")
        return done(f"exit code: 0\n{out}", exit_code=0, watch="simulated")
    if op == "write":
        put(path, str(args.get("content") or ""))
        return done(f"Wrote {rel(path)}.")
    if path not in files:
        return _error(f"{path}: No such file or directory")
    text = files[path][0].decode("utf-8", "replace")
    if op == "read":
        start = max(1, int(args.get("offset") or 1))
        rows = text.splitlines()[start - 1:start - 1 + int(args.get("limit") or 2000)]
        return done("\n".join(f"{n:>6}\t{line}" for n, line in enumerate(rows, start)))
    if op == "edit":
        old, new = str(args.get("old") or ""), str(args.get("new") or "")
        count = text.count(old) if old else 0
        if not count:
            return _error(f"old text not found in {path}. Read the file and copy the exact text.")
        if count > 1 and not args.get("replace_all"):
            return _error(f"old text occurs {count} times in {path}. Add surrounding context to make it unique, or set replace_all=true.")
        put(path, text.replace(old, new))
        return done(f"Edited {rel(path)}: {count} replacement{'s' if count != 1 else ''}.")
    return _error(f"unknown operation {op!r}")
