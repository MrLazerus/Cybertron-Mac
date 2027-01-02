"""Admin authentication (SPEC 4.1): no login by default, optional scrypt password with hashed
session tokens; CSRF checks and rate limit.

Modes (``CYBERTRON_AUTH``). ``none`` (default): there is no login. Every request is the admin, no
cookie is set or read, and the login routes answer 409. What is left to protect the UI from web
pages in the admin's browser is checked on every request in BOTH modes: the Host allow-list
(hostcheck.py), the Origin / Sec-Fetch-Site check on every ``/api`` request (and a mandatory
Origin on the VNC WebSocket), and the ``X-Cybertron: 1`` header on every mutating request. Who can
connect at all is a network matter (access.py, gridctl firewall-sync). ``password``: the model
described below.

Session model. The ``cybertron_session`` cookie alone is a weak credential on plain HTTP: browsers send
it to *every* port of the host, so a web server started by a program on another port receives it. A
session can therefore be bound to a second secret, the session key, which is returned once in the
JSON body of login/setup/password and must come back in the ``X-Cybertron-Key`` header of every
authenticated request (the client keeps it in web storage, which is scoped to the exact origin
including the port). Requests that cannot carry a header (WebSocket, <img>, downloads) use a
one-time ticket from ``POST /api/ticket`` in the query string instead. A client opts in by
sending ``"session_key": true`` with its credentials; ``CYBERTRON_SESSION_KEY=required`` makes
every session bound.

Rate limits reserve their slot synchronously, before the first ``await`` of a request, so
concurrent requests cannot all pass the check before any failure is recorded.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import concurrent.futures
import hashlib
import hmac
import logging
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

from .api_util import ApiError, as_str, get_ctx, json_response, read_json, refuse_while_frozen

log = logging.getLogger("cybertron.auth")

COOKIE = "cybertron_session"
SESSION_DAYS = 30
CSRF_HEADER = "X-Cybertron"
KEY_HEADER = "X-Cybertron-Key"
TICKET_PARAM = "ticket"
TICKET_TTL = 30.0
MAX_TICKETS = 2000
MIN_PASSWORD = 8
MAX_PASSWORD = 1024

_SCRYPT_N = 2**15
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_MAXMEM = 2**27

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Reachable without a session.
PUBLIC_API = frozenset({"/api/auth", "/api/setup", "/api/login", "/api/logout"})
# Password attempts: LOGIN_LIMIT per LOGIN_WINDOW seconds per client address, then one attempt
# every LOGIN_TRICKLE seconds (so the real admin is slowed down, not locked out, while somebody
# else at the same address keeps failing). Setup and password change are strict (no trickle).
LOGIN_LIMIT = 5
LOGIN_WINDOW = 60.0
LOGIN_TRICKLE = 5.0
# scrypt costs ~100 ms and 32 MiB per call: one worker, short queue.
SCRYPT_MAX_WAITING = 8

# Reachable without the CSRF header (the login page posts these before any app JS state exists).
NO_CSRF_HEADER = frozenset({"/api/setup", "/api/login"})
# While an upgrade copies the database or works on it, every other request that changes something is refused
# (api_update.py). Login and logout do not get that far, a ticket is only in memory, and the kill switch must
# always work: api_core.post_kill refuses to switch it off. Upgrades from this page can be switched off at any time
# too, and api_update.post_web refuses to switch them on. First setup is refused in post_setup. /api/storage/stop ends
# what storage.py does, which refuses changes in the same way. Ending what runs on the GPU must not wait either.
WHILE_FROZEN = frozenset({"/api/ticket", "/api/kill", "/api/update/web", "/api/storage/stop",
                          "/api/gpu/off", "/api/gpu/stop", "/api/gpu/pause"})


# -- password hashing ------------------------------------------------------------------------
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P,
        maxmem=_SCRYPT_MAXMEM, dklen=32,
    )
    return "scrypt${}${}${}${}${}".format(
        _SCRYPT_N, _SCRYPT_R, _SCRYPT_P,
        base64.b64encode(salt).decode("ascii"), base64.b64encode(digest).decode("ascii"),
    )


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        return False
    try:
        scheme, n, r, p, salt_b64, hash_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
        digest = hashlib.scrypt(
            password.encode("utf-8"), salt=salt, n=int(n), r=int(r), p=int(p),
            maxmem=_SCRYPT_MAXMEM, dklen=len(expected),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, expected)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class RateLimiter:
    """Sliding window per key: ``limit`` attempts within ``window`` seconds.

    ``acquire(key)`` checks and reserves in one synchronous step; callers ``reset(key)`` on
    success, so what stays in the window are failed and unfinished attempts. With ``trickle``
    seconds set, a key that has used up its window is still admitted once per ``trickle``
    seconds instead of being refused until the window clears.
    """

    def __init__(self, limit: int = 5, window: float = 60.0, clock=time.monotonic, trickle: float | None = None):
        self.limit = limit
        self.window = window
        self.trickle = trickle
        self._clock = clock
        self._hits: dict[str, collections.deque] = {}

    def _prune(self, key: str) -> collections.deque:
        now = self._clock()
        dq = self._hits.get(key)
        if dq is None:
            dq = self._hits[key] = collections.deque()
        while dq and now - dq[0] >= self.window:
            dq.popleft()
        return dq

    def _sweep(self, keep: str) -> None:
        if len(self._hits) > 10000:  # bound memory under address-spraying
            for k in [k for k in self._hits if k != keep]:
                if not self._prune(k):
                    self._hits.pop(k, None)

    def _wait(self, dq: collections.deque) -> int:
        now = self._clock()
        if len(dq) < self.limit:
            return 0
        if self.trickle is not None:
            left = self.trickle - (now - dq[-1])
            return 0 if left <= 0 else max(1, int(left) + 1)
        return max(1, int(self.window - (now - dq[0])) + 1)

    def retry_after(self, key: str) -> int:
        """0 if the key may try now, otherwise seconds until it may. Does not reserve."""
        dq = self._prune(key)
        wait = self._wait(dq)
        if not dq:
            self._hits.pop(key, None)
        return wait

    def acquire(self, key: str) -> int:
        """Reserve an attempt. 0 = admitted (and counted); otherwise seconds to wait (nothing
        is counted, so refused requests do not extend the lockout)."""
        self._sweep(key)
        dq = self._prune(key)
        wait = self._wait(dq)
        if wait:
            return wait
        dq.append(self._clock())
        return 0

    def fail(self, key: str) -> None:
        """Count an attempt without checking (kept for callers that check separately)."""
        self._sweep(key)
        self._prune(key).append(self._clock())

    def reset(self, key: str) -> None:
        self._hits.pop(key, None)


class Auth:
    def __init__(self, db, data_dir: Path, setup_token_file: Path | None = None, *,
                 require_session_key: bool | None = None, mode: str = "password"):
        if mode not in ("none", "password"):
            raise ValueError(f"unknown auth mode {mode!r}")
        self.mode = mode
        self.db = db
        self.data_dir = Path(data_dir)
        self.setup_token_file = Path(setup_token_file) if setup_token_file else None
        if require_session_key is None:
            require_session_key = os.environ.get("CYBERTRON_SESSION_KEY", "").strip().lower() in (
                "required", "require", "1", "on", "true")
        self.require_session_key = bool(require_session_key)
        # Separate buckets: failures of one kind never lock out another.
        self.login_limiter = RateLimiter(LOGIN_LIMIT, LOGIN_WINDOW, trickle=LOGIN_TRICKLE)
        self.setup_limiter = RateLimiter(5, 60.0)
        self.password_limiter = RateLimiter(5, 60.0)
        self.limiter = self.login_limiter       # historical name
        self._scrypt_pool: concurrent.futures.ThreadPoolExecutor | None = None
        self._scrypt_waiting = 0
        self._tickets: dict[str, tuple[str, str, float]] = {}   # ticket hash -> (session hash, path, deadline)
        self.purge_sessions()

    # -- password ----------------------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        """False in ``none`` mode: there is no login and every request is the admin."""
        return self.mode == "password"

    @property
    def setup_required(self) -> bool:
        return self.enabled and not self.db.get_setting("admin_pw")

    async def _scrypt(self, fn, *args):
        """Run a scrypt computation on the dedicated single worker. Bounded queue: a flood of
        password attempts can neither fan out over the default executor nor pile up here."""
        if self._scrypt_waiting >= SCRYPT_MAX_WAITING:
            raise ApiError(503, "The Grid is busy checking passwords. Try again shortly.", {"Retry-After": "2"})
        if self._scrypt_pool is None:
            self._scrypt_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="cybertron-scrypt")
        self._scrypt_waiting += 1
        try:
            return await asyncio.get_running_loop().run_in_executor(self._scrypt_pool, fn, *args)
        finally:
            self._scrypt_waiting -= 1

    async def set_password(self, password: str) -> None:
        hashed = await self._scrypt(hash_password, password)
        self.db.set_setting("admin_pw", hashed)

    async def check_password(self, password: str) -> bool:
        stored = self.db.get_setting("admin_pw")
        if not stored:
            return False
        return await self._scrypt(verify_password, password, stored)

    def close(self) -> None:
        pool, self._scrypt_pool = self._scrypt_pool, None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)

    # -- setup token ---------------------------------------------------------------------------
    def setup_token(self) -> str | None:
        """Content of the setup-token file. If the provisioned file is absent (dev machine),
        a token is generated once under the data dir and its path is logged."""
        candidates = []
        if self.setup_token_file:
            candidates.append(self.setup_token_file)
        local = self.data_dir / "setup-token"
        candidates.append(local)
        for path in candidates:
            try:
                token = path.read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if token:
                return token
        try:
            token = secrets.token_urlsafe(18)
            fd = os.open(str(local), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(token + "\n")
            log.warning("no setup token was provisioned; generated one at %s", local)
            return token
        except OSError:
            log.exception("could not create a setup token")
            return None

    def check_setup_token(self, supplied: str) -> bool:
        token = self.setup_token()
        if not token or not supplied:
            return False
        return hmac.compare_digest(token.encode("utf-8"), supplied.strip().encode("utf-8"))

    # -- sessions ------------------------------------------------------------------------------
    def create_session(self, bind: bool = False) -> str | tuple[str, str]:
        """New session. Unbound: returns the cookie token. ``bind=True``: returns
        ``(token, key)``; the session then only works together with its key (or a ticket)."""
        token = secrets.token_urlsafe(32)
        key = secrets.token_urlsafe(32) if bind else None
        now = datetime.now(timezone.utc)
        self.db.x(
            "INSERT INTO sessions(token_hash, created_at, expires_at, key_hash) VALUES(?,?,?,?)",
            (_token_hash(token), _iso(now), _iso(now + timedelta(days=SESSION_DAYS)),
             _token_hash(key) if key else None),
        )
        return (token, key) if bind else token

    def _session_row(self, token: str | None) -> dict | None:
        if not token or len(token) > 200:
            return None
        row = self.db.one("SELECT token_hash, expires_at, key_hash FROM sessions WHERE token_hash=?",
                          (_token_hash(token),))
        if row is None or not (row["expires_at"] or "") > _iso(datetime.now(timezone.utc)):
            return None
        return row

    def check_session(self, token: str | None) -> bool:
        """True when the cookie token names a live session (says nothing about its key)."""
        return self._session_row(token) is not None

    def session_bound(self, token: str | None) -> bool:
        row = self._session_row(token)
        return bool(row and row["key_hash"])

    def drop_session(self, token: str | None) -> None:
        # It looks first: anybody can ask for a logout, and a write ends what storage.py may be doing.
        if token and self.db.one("SELECT 1 AS n FROM sessions WHERE token_hash=?", (_token_hash(token),)):
            self.db.x("DELETE FROM sessions WHERE token_hash=?", (_token_hash(token),))

    def drop_all_sessions(self) -> None:
        self.db.x("DELETE FROM sessions")
        self._tickets.clear()

    def purge_sessions(self) -> None:
        self.db.x("DELETE FROM sessions WHERE expires_at <= ?", (_iso(datetime.now(timezone.utc)),))

    # -- one-time tickets (for requests that cannot carry the key header) --------------------------
    def _purge_tickets(self) -> None:
        now = time.monotonic()
        for k in [k for k, v in self._tickets.items() if v[2] <= now]:
            self._tickets.pop(k, None)
        while len(self._tickets) >= MAX_TICKETS:       # oldest first (dicts keep insertion order)
            self._tickets.pop(next(iter(self._tickets)))

    def issue_ticket(self, session_token: str, path: str) -> str:
        self._purge_tickets()
        ticket = secrets.token_urlsafe(24)
        self._tickets[_token_hash(ticket)] = (_token_hash(session_token), path, time.monotonic() + TICKET_TTL)
        return ticket

    def redeem_ticket(self, ticket: str | None, session_hash: str, path: str) -> bool:
        """Single use: a ticket is spent by the first request that presents it, valid or not."""
        if not ticket or len(ticket) > 200:
            return False
        entry = self._tickets.pop(_token_hash(ticket), None)
        if entry is None:
            return False
        owner, ticket_path, deadline = entry
        return (hmac.compare_digest(owner, session_hash) and ticket_path == path
                and time.monotonic() < deadline)

    # -- request state -------------------------------------------------------------------------
    def has_session(self, request: web.Request) -> bool:
        """The request carries a live session cookie (enough to be served the app shell; the
        API additionally wants the session key, see ``is_authenticated``)."""
        if not self.enabled:
            return True
        return (not self.setup_required) and self.check_session(request.cookies.get(COOKIE))

    def _authenticate(self, request: web.Request) -> bool:
        if not self.enabled:
            return True
        if self.setup_required:
            return False
        row = self._session_row(request.cookies.get(COOKIE))
        if row is None:
            return False
        key_hash = row["key_hash"]
        if not key_hash:
            # Cookie-only session of a client that did not ask for a key.
            return not self.require_session_key
        supplied = request.headers.get(KEY_HEADER)
        if supplied and len(supplied) <= 200 and hmac.compare_digest(_token_hash(supplied), key_hash):
            return True
        if request.method == "GET":
            return self.redeem_ticket(request.query.get(TICKET_PARAM), row["token_hash"], request.path)
        return False

    def is_authenticated(self, request: web.Request) -> bool:
        cached = request.get("cybertron_authed")
        if cached is None:
            cached = self._authenticate(request)
            request["cybertron_authed"] = cached
        return cached


# -- request checks --------------------------------------------------------------------------
def origin_ok(request: web.Request) -> bool:
    """True when there is no Origin header or it names the host the request was sent to.

    No Origin at all is accepted on purpose (except on the WebSocket, see vnc.py): that is curl,
    a script, or a same-origin GET. A page of another site cannot produce it on a request that
    matters: every state-changing request also needs the ``X-Cybertron`` header, a header makes
    the browser send a CORS preflight, and every CORS request carries Origin. More than one
    Origin header is refused: only the first would be compared."""
    origins = request.headers.getall("Origin", ())
    if not origins:
        return True
    if len(origins) != 1:
        return False
    origin = origins[0]
    host = (request.headers.get("Host") or "").strip().lower()
    try:
        netloc = urlsplit(origin).netloc.strip().lower()
    except ValueError:
        return False
    return bool(netloc) and bool(host) and netloc == host


def fetch_site_ok(request: web.Request) -> bool:
    """False when the browser itself says the request was made by another site. ``Sec-Fetch-Site``
    cannot be set by page script; browsers send it on trustworthy origins (https, localhost).
    ``same-site`` is refused too: that is a page on another port of this host, which is where a
    program's own web server lives. Absent (older browser, plain http, curl) or ``none`` (typed
    address, bookmark) passes."""
    site = request.headers.get("Sec-Fetch-Site")
    return site is None or site.strip().lower() in ("same-origin", "none")


def client_ip(request: web.Request) -> str:
    return request.remote or "unknown"


def _set_cookie(request: web.Request, response: web.Response, token: str) -> None:
    response.set_cookie(
        COOKIE, token, max_age=SESSION_DAYS * 86400, path="/", httponly=True,
        samesite="Strict", secure=request.secure,
    )


def _clear_cookie(request: web.Request, response: web.Response) -> None:
    response.set_cookie(
        COOKIE, "", max_age=0, expires="Thu, 01 Jan 1970 00:00:00 GMT", path="/", httponly=True,
        samesite="Strict", secure=request.secure,
    )


@web.middleware
async def auth_middleware(request: web.Request, handler):
    path = request.path
    if not path.startswith("/api/"):
        return await handler(request)
    auth: Auth = get_ctx(request).auth
    # Every /api request, reads included (state, files, screenshots, the SSE stream): another
    # origin must not even get the request through. Without a login these checks, the Host
    # allow-list and the CSRF header below are all that stands between a web page and the grid.
    if not origin_ok(request) or not fetch_site_ok(request):
        raise ApiError(403, "Cross-origin request refused")
    if request.method not in SAFE_METHODS:
        if path not in NO_CSRF_HEADER and request.headers.get(CSRF_HEADER) != "1":
            raise ApiError(403, f"Missing {CSRF_HEADER} header")
    if path in PUBLIC_API:
        return await handler(request)
    if not auth.is_authenticated(request):
        raise ApiError(401, "Not authenticated")
    if request.method not in SAFE_METHODS and path not in WHILE_FROZEN:
        request["changes"] = True       # asked once more when its body is there (api_util.body_is_read)
        refuse_while_frozen(get_ctx(request))
    return await handler(request)


# -- routes ------------------------------------------------------------------------------------
def _new_password(data: dict, key: str = "password") -> str:
    password = data.get(key)
    if not isinstance(password, str):
        raise ApiError(400, f"{key} is required")
    if len(password) < MIN_PASSWORD:
        raise ApiError(400, f"Password must be at least {MIN_PASSWORD} characters")
    if len(password) > MAX_PASSWORD:
        raise ApiError(400, "Password is too long")
    return password


def _reserve(limiter: RateLimiter, key: str) -> None:
    """Take a rate-limit slot for this request or refuse it. Must run before the first await of
    the handler: the slot is counted now, and only a success gives it back (``reset``). A request
    that dies in between (bad JSON, disconnect, cancellation) keeps its slot on purpose."""
    wait = limiter.acquire(key)
    if wait:
        raise ApiError(429, "Too many failed attempts. Try again shortly.", {"Retry-After": str(wait)})


def _login_enabled(auth: Auth) -> None:
    if not auth.enabled:
        raise ApiError(409, "Login is disabled on this grid (CYBERTRON_AUTH=none): there is nothing to sign in to")


def _wants_key(auth: Auth, data: dict) -> bool:
    return auth.require_session_key or data.get("session_key") is True


def _session_reply(request: web.Request, auth: Auth, bind: bool) -> web.Response:
    """``{"ok": true}`` plus the session cookie; for a bound session also its key (shown once)."""
    body: dict = {"ok": True}
    if bind:
        token, key = auth.create_session(bind=True)
        body["session_key"] = key
    else:
        token = auth.create_session()
    response = json_response(body)
    _set_cookie(request, response, token)
    return response


async def get_auth(request: web.Request) -> web.Response:
    auth: Auth = get_ctx(request).auth
    return json_response({
        "setup_required": auth.setup_required,
        "authenticated": auth.is_authenticated(request),
        "auth": auth.mode,
    })


async def post_setup(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    auth: Auth = ctx.auth
    _login_enabled(auth)
    if not auth.setup_required:
        raise ApiError(409, "Setup has already been completed")
    refuse_while_frozen(ctx)
    ip = client_ip(request)
    _reserve(auth.setup_limiter, ip)
    data = await read_json(request)
    token = as_str(data, "token", max_len=400, required=True)
    if not auth.check_setup_token(token):
        ctx.audit.log("system", "auth.setup_failed", {"ip": ip})
        raise ApiError(403, "Invalid setup token")
    auth.setup_limiter.reset(ip)        # the caller holds the token; a weak password is not an attack
    password = _new_password(data)
    async with ctx.auth_lock:
        if not auth.setup_required:
            raise ApiError(409, "Setup has already been completed")
        refuse_while_frozen(ctx)
        await auth.set_password(password)
    ctx.audit.log("user", "auth.setup", {"ip": ip})
    return _session_reply(request, auth, _wants_key(auth, data))


async def post_login(request: web.Request) -> web.Response:
    ctx = get_ctx(request)
    auth: Auth = ctx.auth
    _login_enabled(auth)
    if auth.setup_required:
        raise ApiError(409, "Setup required")
    ip = client_ip(request)
    _reserve(auth.login_limiter, ip)
    data = await read_json(request)
    password = data.get("password")
    if not isinstance(password, str) or not password or len(password) > MAX_PASSWORD:
        raise ApiError(401, "Wrong password")
    if not await auth.check_password(password):
        ctx.audit.log("system", "auth.login_failed", {"ip": ip})
        raise ApiError(401, "Wrong password")
    auth.login_limiter.reset(ip)
    auth.purge_sessions()
    ctx.audit.log("user", "auth.login", {"ip": ip})
    return _session_reply(request, auth, _wants_key(auth, data))


async def post_logout(request: web.Request) -> web.Response:
    auth: Auth = get_ctx(request).auth
    _login_enabled(auth)
    auth.drop_session(request.cookies.get(COOKIE))
    response = json_response({"ok": True})
    _clear_cookie(request, response)
    return response


async def post_password(request: web.Request) -> web.Response:
    """Change the admin password; every other session is signed out."""
    ctx = get_ctx(request)
    auth: Auth = ctx.auth
    _login_enabled(auth)
    ip = client_ip(request)
    cookie = request.cookies.get(COOKIE) or ""
    # Keyed by the (authenticated) session, not the address: bad logins from the same address
    # cannot block a signed-in admin from changing the password, and vice versa.
    bucket = "session:" + _token_hash(cookie)
    was_bound = auth.session_bound(cookie)
    _reserve(auth.password_limiter, bucket)
    data = await read_json(request)
    current = data.get("current")
    if not isinstance(current, str) or not current or len(current) > MAX_PASSWORD:
        raise ApiError(403, "Current password is wrong")
    if not await auth.check_password(current):
        ctx.audit.log("system", "auth.password_change_failed", {"ip": ip})
        raise ApiError(403, "Current password is wrong")
    auth.password_limiter.reset(bucket)
    password = _new_password(data)
    refuse_while_frozen(ctx)
    await auth.set_password(password)
    auth.drop_all_sessions()
    ctx.audit.log("user", "auth.password_changed", {"ip": ip})
    return _session_reply(request, auth, was_bound or _wants_key(auth, data))


async def post_ticket(request: web.Request) -> web.Response:
    """One-time, short-lived ticket for a single GET that cannot carry the session-key header
    (the VNC WebSocket, an <img>, a download link): ``{"path": "/api/programs/3/vnc"}`` ->
    ``{"ticket", "expires_in"}``; append ``?ticket=<ticket>`` to that exact path. Without a login
    (``none`` mode) a ticket is still issued so clients need no special case; nothing checks it."""
    auth: Auth = get_ctx(request).auth
    data = await read_json(request)
    path = as_str(data, "path", max_len=400, required=True).split("?", 1)[0].split("#", 1)[0]
    if not path.startswith("/api/") or path in PUBLIC_API or path == "/api/ticket":
        raise ApiError(400, "path must be an /api/ path")
    ticket = auth.issue_ticket(request.cookies.get(COOKIE) or "", path)
    return json_response({"ticket": ticket, "expires_in": int(TICKET_TTL), "param": TICKET_PARAM})


def setup_routes(app: web.Application) -> None:
    app.router.add_get("/api/auth", get_auth)
    app.router.add_post("/api/setup", post_setup)
    app.router.add_post("/api/login", post_login)
    app.router.add_post("/api/logout", post_logout)
    app.router.add_post("/api/password", post_password)
    app.router.add_post("/api/ticket", post_ticket)
