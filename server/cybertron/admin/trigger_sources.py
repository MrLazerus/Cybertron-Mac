"""Where triggers look for something new (SPEC section 13.6). Every source only reads.

``look(...)`` gets the state of the last look and returns ``(new state, events)``. The first look only remembers what is
there already, so that switching a trigger on starts nothing. An event is ``(what, data)``: a short line for the user, and
the contents, which come from outside and are never more than data.
"""

from __future__ import annotations

import asyncio
import base64
import email
import email.policy
import hashlib
import imaplib
import re
import ssl
from email.message import EmailMessage
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from ..programd_client import ProgramdError

MAX_NAMES = 5000                # in a folder that is watched
MAX_MAILS = 5                   # in one look; the rest comes with the next one
MAX_MAIL = 256 * 1024
MAX_DATA = 16_000
MAX_REFS = 4 * 1024 * 1024
TIMEOUT_S = 30.0


class SourceError(Exception):
    """Why a source could not be looked at, in words for the user."""


def line(text: Any, limit: int = 200) -> str:
    return " ".join("".join(c if c.isprintable() else " " for c in str(text or "")).split())[:limit]


def cut(text: str) -> str:
    return text if len(text) <= MAX_DATA else text[:MAX_DATA] + "\n[... %d more characters are left out]" % (len(text) - MAX_DATA)


# -- a folder -----------------------------------------------------------------------------------------
async def look_folder(ctx: Any, slug: str, config: dict, state: dict) -> tuple[dict, list]:
    """New names only. A file counts once its size has stayed the same from one look to the next."""
    try:
        listing = await ctx.programd.list_files(slug, config["path"])
    except ProgramdError as exc:
        raise SourceError("The folder %s cannot be read: %s" % (config["path"], line(exc))) from exc
    now = {str(e["name"]): e.get("size") or 0 for e in listing.get("entries", []) if e.get("type") == "file" and not str(e.get("name", "")).startswith(".")}
    if len(now) > MAX_NAMES:
        raise SourceError("There are more than %d files in this folder." % MAX_NAMES)
    place = "%s:%s" % (slug, config["path"])
    if state.get("place") != place:
        return {"place": place, "known": sorted(now), "growing": {}}, []
    known, growing = set(state.get("known") or []), state.get("growing") or {}
    fresh = [name for name in now if name not in known]
    ready = sorted(name for name in fresh if growing.get(name) == now[name])[:20]
    new = {"place": place, "known": sorted((known & set(now)) | set(ready)), "growing": {name: now[name] for name in fresh if name not in ready}}
    if not ready:
        return new, []
    what = "New file in %s: %s" % (config["path"], line(ready[0])) if len(ready) == 1 else "%d new files in %s" % (len(ready), config["path"])
    return new, [(what, "Folder: %s\nNew files:\n%s" % (config["path"], "\n".join("- " + line(name, 300) for name in ready)))]


# -- a code push --------------------------------------------------------------------------------------
def check_repository(url: str) -> str:
    """The address in one form. Raises ValueError with a text for the user."""
    parts = urlsplit(url.strip())
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment or len(url) > 500:
        raise ValueError("Write the https address of the repository, such as https://example.com/team/project.git, without a password in it.")
    return url.strip().rstrip("/")


def read_refs(raw: bytes) -> dict[str, str]:
    """branch -> commit, from the answer of a git server (protocol v0/v1: pkt-lines)."""
    refs, at = {}, 0
    while at + 4 <= len(raw):
        try:
            size = int(raw[at:at + 4], 16)
        except ValueError:
            raise SourceError("This address does not answer like a git server.") from None
        if size < 4:
            at += 4
            continue
        found = re.match(rb"([0-9a-f]{40,64}) refs/heads/([^\0\n]+)", raw[at + 4:at + size])
        if found:
            refs[found[2].decode("utf-8", "replace")] = found[1].decode("ascii")
        at += size
    return refs


async def look_push(http: aiohttp.ClientSession, config: dict, secret: str, state: dict) -> tuple[dict, list]:
    """Asks the server for its branches, as ``git ls-remote`` does. Nothing is downloaded."""
    url, branch = config["url"], config["branch"]
    headers = {"User-Agent": "git/2.0 (cybertron)"}
    if secret:
        headers["Authorization"] = "Basic " + base64.b64encode(("x-access-token:" + secret).encode()).decode()
    raw = None
    for ending in ("", ".git") if not url.endswith(".git") else ("",):
        try:
            # No redirects: the key would go along to wherever the server points.
            async with http.get(url + ending + "/info/refs?service=git-upload-pack", headers=headers, allow_redirects=False,
                                timeout=aiohttp.ClientTimeout(total=TIMEOUT_S)) as answer:
                if answer.status in (401, 403):
                    raise SourceError("The repository is private, or the key for it is wrong.")
                if answer.status == 200 and "git-upload-pack" in answer.headers.get("Content-Type", ""):
                    raw = b""
                    async for chunk in answer.content.iter_chunked(65536):
                        raw += chunk
                        if len(raw) > MAX_REFS:
                            raise SourceError("The repository has too many branches and tags.")
                    break
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            raise SourceError("The server of the repository cannot be reached.") from exc
    if raw is None:
        raise SourceError("There is no repository at this address.")
    commit = read_refs(raw).get(branch)
    if commit is None:
        raise SourceError("The repository has no branch named %s." % line(branch, 80))
    place = "%s#%s" % (url, branch)
    if state.get("place") != place or state.get("commit") == commit:
        return {"place": place, "commit": commit}, []
    return {"place": place, "commit": commit}, [("New code in %s (%s)" % (urlsplit(url).path.strip("/"), branch),
                                                 "Repository: %s\nBranch: %s\nBefore: %s\nNow: %s" % (url, branch, state.get("commit"), commit))]


# -- email --------------------------------------------------------------------------------------------
class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        self._skip += tag in ("script", "style", "head")
        if tag in ("p", "br", "div", "tr", "li"):
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        self._skip -= tag in ("script", "style", "head") and self._skip > 0

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def read_mail(raw: bytes) -> tuple[str, str]:
    """(what, data) of one message: sender, subject, and its text. Attachments are only named."""
    message = email.message_from_bytes(raw, policy=email.policy.default)
    assert isinstance(message, EmailMessage)

    def header(name: str) -> str:
        try:
            return line(message.get(name))
        except Exception:           # the headers of a mail can be broken in any way
            return ""
    text, files = "", []
    try:
        body = message.get_body(preferencelist=("plain", "html"))
        if body is not None:
            text = body.get_content()
            if body.get_content_type() == "text/html":
                parser = _Text()
                parser.feed(text)
                text = re.sub(r"\n\s*\n+", "\n\n", "".join(parser.parts)).strip()
        files = [line(part.get_filename() or "without a name", 100) for part in message.iter_attachments()][:20]
    except Exception:
        text = text or "(The text of this message could not be read.)"
    data = "From: %s\nSubject: %s\nDate: %s\n%s\n%s" % (header("From"), header("Subject"), header("Date"),
                                                         "Attachments (not loaded): %s\n" % ", ".join(files) if files else "", text)
    return "New email from %s: %s" % (header("From") or "nobody", header("Subject") or "(no subject)"), cut(data)


def _quoted(text: str) -> str:
    return '"%s"' % text.replace("\\", "\\\\").replace('"', '\\"')


def _look_mail(config: dict, secret: str, state: dict, context: ssl.SSLContext, most: int) -> tuple[dict, list]:
    try:
        box = imaplib.IMAP4_SSL(config["host"], config["port"], ssl_context=context, timeout=TIMEOUT_S)
    except ssl.SSLCertVerificationError as exc:
        raise SourceError("The certificate of the mail server is not valid, so the password was not sent.") from exc
    except OSError as exc:
        raise SourceError("The mail server cannot be reached.") from exc
    try:
        try:
            box.login(config["user"], secret)
        except (imaplib.IMAP4.error, UnicodeError) as exc:
            raise SourceError("The mail server does not accept the name or the password. Many providers want an app password here.") from exc
        ok, _ = box.select(_quoted(config["folder"]), readonly=True)            # nothing is marked as read
        if ok != "OK":
            raise SourceError("There is no mail folder named %s." % line(config["folder"], 80))
        validity = (box.response("UIDVALIDITY")[1] or [b"0"])[0]
        place = "%s/%s/%s/%s" % (config["host"], config["user"], config["folder"], (validity or b"0").decode("ascii", "replace"))
        last = state.get("uid") if state.get("place") == place else None
        ok, found = box.uid("SEARCH", "UID %d:*" % (last + 1) if last is not None else "UID *")
        uids = sorted(int(n) for n in (found[0] or b"").split()) if ok == "OK" else []
        if last is None:
            return {"place": place, "uid": max(uids, default=0)}, []
        events = []
        for uid in [n for n in uids if n > last][:most]:                   # "5:*" also finds the last one when it is below 5
            ok, parts = box.uid("FETCH", str(uid), "(BODY.PEEK[]<0.%d>)" % MAX_MAIL)
            if ok != "OK":
                if not events:
                    raise SourceError("The mail server does not hand out a new mail.")
                break                                                           # this one again with the next look
            raw = next((p[1] for p in parts if isinstance(p, tuple)), None)     # None: it was deleted meanwhile
            last = uid
            if raw is not None:
                what, data = read_mail(raw)
                if config["sender"].lower() in _header(raw, "From").lower() and config["subject"].lower() in _header(raw, "Subject").lower():
                    events.append((what, data))
        return {"place": place, "uid": last}, events
    except (imaplib.IMAP4.error, OSError, ValueError) as exc:
        raise SourceError("The mail server gave an answer that could not be used.") from exc
    finally:
        try:
            box.logout()
        except (imaplib.IMAP4.error, OSError):
            pass


def _header(raw: bytes, name: str) -> str:
    try:
        return line(email.message_from_bytes(raw, policy=email.policy.default).get(name), 1000)
    except Exception:
        return ""


async def look_mail(config: dict, secret: str, state: dict, context: ssl.SSLContext | None = None, most: int = MAX_MAILS) -> tuple[dict, list]:
    return await asyncio.to_thread(_look_mail, config, secret, state, context or ssl.create_default_context(), min(most, MAX_MAILS))


# -- a web form ---------------------------------------------------------------------------------------
def read_form(values: dict) -> tuple[str, str]:
    lines = ["%s: %s" % (line(key, 100), str(value)[:4000]) for key, value in list(values.items())[:50]]
    return "A web form was sent", cut("\n".join(lines) or "(The form was empty.)")


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8", "replace")).hexdigest()
