"""ProgramService: program records + live state (SPEC 4.2 Program, 4.6).

``get(program_id)`` merges the stored row, ``ctx.runtime.status(program_id)`` and the desktop state.
``get``/``list``/``publish`` are synchronous and use the cached desktop state so the agent loop
can call them freely; their results may also be awaited. Route handlers use ``get_fresh`` /
``list_fresh`` which first refresh a stale desktop state (cached ~3 s).

Desktop state: "running" once programd answers its health check; otherwise gridctl program-status decides
between "starting", "stopped" and "failed".
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import time
import unicodedata

from cybertron_common import hostgpu, localnet
from cybertron_common import images as imagelib

from . import audience, code_store, outside, serialize, teams
from .api_util import ApiError, as_bool, as_int, as_str, maintenance, refuse_while_frozen, runtime_call
from .programd_client import ProgramdError, image_mime
from .gridctl import GridctlBusy, GridctlError

log = logging.getLogger("cybertron.programs")

DISPLAY_BASE = 10
MAX_PROGRAMS = 64
DESKTOP_TTL = 3.0
SCREENSHOT_TTL = 2.0
POLL_INTERVAL = 5.0
IDLE_RECHECK = 20.0        # how often the poller re-checks a stopped/failed desktop
WATCH_SECONDS = 240.0
FIREWALL_RECHECK = 60.0    # how often a running program's isolation rules are re-checked via gridctl
ACCESS_TTL = 60.0          # how old the VM's word about a program's access may be when a message is delivered

ALERT_NO_SANDBOX = ("The browser on this desktop is running WITHOUT its sandbox (--no-sandbox). Web pages it "
                    "opens are not contained. Fix the sandbox (re-run provisioning) and restart the desktop.")
ALERT_FIREWALL = ("This program's firewall rules are not active on the VM: its network isolation is not "
                  "enforced right now. gridctl reloads them within a minute; if this stays, check "
                  "'systemctl status cybertron-firewall' on the VM.")
# The order of the program list everywhere (sidebar, Grid View, every program list of the API).
# ``position`` is set by ``reorder`` (PUT /api/programs/order); ``id`` breaks ties.
ORDER_BY = "ORDER BY position, id"
# Program picture (replaces the initials in the UI; the model never sees it). The browser sends
# a 128x128 square; the server takes any PNG/JPEG/WebP within these limits, judged by content.
AVATAR_MAX_BYTES = 200 * 1024
AVATAR_MAX_SIDE = 512
AVATAR_TYPES = ("image/png", "image/jpeg", "image/webp")
_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")       # @: secret_requests.grant_of
_SLUG_MAX = 24

EDITABLE = (
    "name", "role", "color", "provider_id", "model", "approval_mode", "allowed_tools",
    "allow_sudo", "allow_internet", "max_steps", "host_gpu_tools", "outside_cards",
)
GPU_IS_ON = "Use GPU is on, and a program with sudo cannot run beside it. Turn Use GPU off in Settings first."
NEVER_AUTO = ("This program was made from a team template. It can ask first, or ask before anything leaves Cybertron, but it "
              "cannot act without asking.")
NETWORK_OPENED = ("This program can reach other machines now. Before that it was cut off and its commands needed no approval card, so its "
                  "desktop was restarted to end everything it had started. Its files stay. If it has set something up that "
                  "starts by itself with the desktop, or changed the files of an MCP server that runs as a command, that can use "
                  "the network without a card.")
NETWORK_OPENED_OFF = ("This program can reach other machines now. Before that it was cut off and its commands needed no approval card. If "
                      "it has set something up then that starts by itself with the desktop, or changed the files of an MCP server "
                      "that runs as a command, that can use the network without a card.")
CARDS_LEFT = ("You are asked before every change now. Before that this program was cut off and its commands needed no approval card, so "
              "its desktop was restarted to end everything it had started.")


class ProgramDict(dict):
    """A Program dict that can also be awaited (yields itself), so both call styles work."""

    def __await__(self):
        async def _self():
            return self
        return _self().__await__()


class _Done:
    """Awaitable no-op returned by synchronous methods that callers might await."""

    def __await__(self):
        return None
        yield  # pragma: no cover - makes this a generator


_DONE = _Done()


def server_port() -> int:
    """The control server's own port (CYBERTRON_PORT): never allowed in a local network list."""
    try:
        port = int(os.environ.get("CYBERTRON_PORT") or 7717)
    except ValueError:
        return 7717
    return port if 1 <= port <= 65535 else 7717


def slugify(name: str) -> str:
    text = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    if not slug:
        slug = "program"
    if not slug[0].isalpha():
        slug = "p" + slug
    return slug[:_SLUG_MAX].rstrip("-")


def check_avatar(data: bytes) -> imagelib.ImageInfo:
    """``data`` as a program picture, or ApiError 413 (too large) / 400 (anything else)."""
    if len(data) > AVATAR_MAX_BYTES:
        raise ApiError(413, "The picture is %s; the limit is %s"
                       % (imagelib.human_size(len(data)), imagelib.human_size(AVATAR_MAX_BYTES)))
    if imagelib.sniff(data) not in AVATAR_TYPES:
        raise ApiError(400, "The picture must be a PNG, JPEG or WebP image (judged by its content)")
    try:
        info = imagelib.inspect(data, AVATAR_MAX_BYTES)
    except imagelib.ImageError as exc:
        raise ApiError(400, "The picture cannot be used: %s" % exc)
    if info.width > AVATAR_MAX_SIDE or info.height > AVATAR_MAX_SIDE:
        raise ApiError(400, "The picture is %dx%d pixels; at most %dx%d is accepted"
                       % (info.width, info.height, AVATAR_MAX_SIDE, AVATAR_MAX_SIDE))
    return info


def avatar_version(data: bytes) -> str:
    """Version of a stored picture: made from its bytes, also its ETag (without the quotes)."""
    return hashlib.sha256(data).hexdigest()[:32]


class ProgramService:
    def __init__(self, ctx) -> None:
        self.ctx = ctx
        self._desk: dict[str, tuple[str, float]] = {}
        # Operator-facing warnings per slug: {"browser": text, "firewall": text} (SPEC 4.2 Program.alerts).
        self._alerts: dict[str, dict[str, str]] = {}
        self._fw_checked: dict[str, float] = {}
        self._changing: list[str] = []      # slugs whose access is being changed right now (_access_changes)
        self._change_count = 0              # goes up at the start and the end of each of those
        self._unsure: set[tuple[str, str]] = set()      # (slug, column) whose last gridctl command did not end well
        self._access_seen: dict[str, float] = {}        # slug -> when the VM last said what the row says about its access
        self._no_firewall: set[str] = set()             # slugs whose firewall rules were not active at that time
        self._locks: dict[tuple[str, int], asyncio.Lock] = {}       # (_one_at_a_time)
        self._probes: dict[str, asyncio.Task] = {}
        self._watchers: dict[str, asyncio.Task] = {}
        self._shots: dict[int, tuple[float, bytes, str]] = {}
        self._shot_locks: dict[int, asyncio.Lock] = {}
        self._create_lock = asyncio.Lock()
        self._poller: asyncio.Task | None = None

    # -- lifecycle -----------------------------------------------------------------------------
    def start(self) -> None:
        if self._poller is None:
            self._poller = asyncio.get_running_loop().create_task(self._poll_loop())
            # A first-start brain review still owed after a restart: watch those desktops, so it
            # starts once they answer even when no browser is open.
            for row in self.ctx.db.q("SELECT slug FROM programs WHERE brain_review='pending'"):
                self._watch(row["slug"])

    async def close(self) -> None:
        tasks = [t for t in [self._poller, *self._watchers.values(), *self._probes.values()] if t]
        self._poller = None
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._watchers.clear()
        self._probes.clear()

    # -- reading -------------------------------------------------------------------------------
    def row(self, program_id: int) -> dict | None:
        return self.ctx.db.one("SELECT * FROM programs WHERE id=?", (int(program_id),))

    def _live(self, program_id: int) -> dict:
        runtime = getattr(self.ctx, "runtime", None)
        live = None
        if runtime is not None:
            try:
                live = runtime.status(program_id)
            except Exception:
                log.exception("runtime.status(%s) failed", program_id)
        return live if isinstance(live, dict) else {}

    def _last_message(self, program_id: int) -> str:
        row = self.ctx.db.one(
            "SELECT content FROM messages WHERE program_id=? AND kind IN ('text','question','error') "
            "AND content IS NOT NULL AND content != '' ORDER BY id DESC LIMIT 1",
            (program_id,),
        )
        if not row:
            return ""
        text = " ".join(str(row["content"])[:400].split())
        return text[:160]

    def desktop_cached(self, slug: str) -> str:
        entry = self._desk.get(slug)
        if entry is None:
            self._schedule_probe(slug)
            return "starting"
        return entry[0]

    def _serialize(self, row: dict) -> ProgramDict:
        program = ProgramDict(serialize.program_static(row))
        desktop = self.desktop_cached(row["slug"])
        live = self._live(row["id"])
        status = live.get("status") or "idle"
        detail = live.get("status_detail") or ""
        if status in ("idle", "offline", "starting", "paused"):
            if desktop == "running":
                status = "paused" if (program["paused"] or status == "paused") else "idle"
            elif desktop == "starting":
                status = "starting"
            elif desktop == "failed":
                status, detail = "error", detail or "The desktop failed to start"
            else:
                status = "offline"
        program["status"] = status
        program["status_detail"] = str(detail)
        program["desktop"] = desktop
        program["control"] = "user" if live.get("control") == "user" else "program"
        program["alerts"] = [text for _, text in sorted(self._alerts.get(row["slug"], {}).items())]
        program["last_message"] = self._last_message(row["id"])
        program["template"] = serialize.program_template(outside.template_row(self.ctx.db, row["id"]))
        messages = self._messages
        program.update(messages.program_info(row["id"]) if messages is not None else
                       {"paused_by": [], "own_paused": None, "team_hold": None, "team_run": None})
        return program

    @property
    def _messages(self):
        """Messages between programs (team_messages.py); None in a test that has no need for them."""
        return getattr(self.ctx, "team_messages", None)

    def get(self, program_id: int) -> ProgramDict | None:
        row = self.row(program_id)
        return self._serialize(row) if row else None

    def list(self) -> list[ProgramDict]:
        return [self._serialize(r) for r in self.ctx.db.q(f"SELECT * FROM programs {ORDER_BY}")]

    def publish(self, program_id: int) -> _Done:
        """Emit program.updated for the program (no-op if it no longer exists)."""
        program = self.get(program_id)
        if program is not None:
            self.ctx.events.publish("program.updated", {"program": program})
            team_service = getattr(self.ctx, "teams", None)
            if team_service is not None:
                # Everything that changes what a program may do ends up here, "always allow" included.
                team_service.program_seen(program)
        return _DONE

    async def get_fresh(self, program_id: int) -> ProgramDict | None:
        row = self.row(program_id)
        if row is None:
            return None
        await self.refresh(row["slug"])
        return self.get(program_id)         # read again: this look may have corrected the row

    async def list_fresh(self) -> list[ProgramDict]:
        rows = self.ctx.db.q("SELECT slug FROM programs")
        if rows:
            await asyncio.gather(*(self.refresh(r["slug"]) for r in rows), return_exceptions=True)
        return self.list()

    # -- desktop state ---------------------------------------------------------------------------
    def _schedule_probe(self, slug: str) -> asyncio.Task | None:
        task = self._probes.get(slug)
        if task is not None and not task.done():
            return task
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        task = loop.create_task(self._probe(slug))
        self._probes[slug] = task
        task.add_done_callback(lambda t, s=slug: self._probe_done(s, t))
        return task

    def _probe_done(self, slug: str, task: asyncio.Task) -> None:
        if self._probes.get(slug) is task:
            self._probes.pop(slug, None)
        if not task.cancelled() and task.exception() is not None:
            log.error("desktop probe for %s failed", slug, exc_info=task.exception())

    def _set_alert(self, slug: str, kind: str, text: str) -> bool:
        """Set or clear (empty text) one warning of a program. True if it changed; a new warning
        is written to the audit log once, when it appears."""
        current = self._alerts.get(slug, {})
        if current.get(kind, "") == text:
            return False
        if text:
            self._alerts.setdefault(slug, {})[kind] = text
            self.ctx.audit.log("system", "security.program_alert", {"slug": slug, "kind": kind, "alert": text})
        else:
            current.pop(kind, None)
            if not current:
                self._alerts.pop(slug, None)
            self.ctx.audit.log("system", "security.program_alert_cleared", {"slug": slug, "kind": kind})
        return True

    async def _probe(self, slug: str) -> str:
        health = await self.ctx.programd.health(slug)
        changed = False
        if health.get("ok"):
            state = "running"
            problem = ""
            if health.get("browser_sandbox") == "off":
                problem = ALERT_NO_SANDBOX
            elif health.get("browser_error"):
                problem = "Browser problem on this desktop: " + str(health["browser_error"])[:400]
            changed = self._set_alert(slug, "browser", problem)
            now = time.monotonic()
            if (not getattr(self.ctx.gridctl, "fake", False)
                    and now - self._fw_checked.get(slug, -FIREWALL_RECHECK) >= FIREWALL_RECHECK):
                self._fw_checked[slug] = now
                st, corrected = await self._program_status(slug)
                if st is not None:
                    changed = self._set_alert(
                        slug, "firewall", ALERT_FIREWALL if st.get("firewall") == "missing" else "") or changed or corrected
        else:
            st, corrected = await self._program_status(slug)
            st = st or {"desktop": "failed"}
            changed = self._set_alert(slug, "browser", "") or corrected
            if "firewall" in st:
                self._fw_checked[slug] = time.monotonic()
                changed = self._set_alert(
                    slug, "firewall", ALERT_FIREWALL if st.get("firewall") == "missing" else "") or changed
            desktop, programd = st.get("desktop"), st.get("programd")
            if desktop == "failed" or (desktop == "active" and programd == "failed"):
                state = "failed"
            elif desktop in ("active", "activating"):
                state = "starting"
            else:
                state = "stopped"
        self._set_desktop(slug, state, republish=changed)
        return state

    def _set_desktop(self, slug: str, state: str, republish: bool = False) -> None:
        previous = self._desk.get(slug, ("starting", 0.0))[0]
        self._desk[slug] = (state, time.monotonic())
        if state != previous or republish:
            row = self.ctx.db.one("SELECT id FROM programs WHERE slug=?", (slug,))
            if row:
                if state != "running":
                    self._shots.pop(row["id"], None)
                self.publish(row["id"])
        if state == "running":
            if previous != "running" and self._messages is not None:
                self._messages.poke()           # messages wait for the desktop of their receiver
            review = getattr(self.ctx, "review", None)
            if review is not None:
                row = self.ctx.db.one("SELECT id FROM programs WHERE slug=?", (slug,))
                if row:
                    review.program_ready(row["id"])

    async def refresh(self, slug: str, force: bool = False) -> str:
        """Desktop state for the slug, probing if the cached value is older than ~3 s."""
        entry = self._desk.get(slug)
        # "starting" is transitional, so it is always re-probed (probes are de-duplicated).
        if (not force and entry is not None and entry[0] != "starting"
                and time.monotonic() - entry[1] < DESKTOP_TTL):
            return entry[0]
        task = self._schedule_probe(slug)
        if task is None:
            return entry[0] if entry else "starting"
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            raise
        except Exception:
            return self._desk.get(slug, ("failed", 0.0))[0]

    def _watch(self, slug: str, until: tuple[str, ...] = ("running", "failed")) -> None:
        """Poll once a second until the desktop settles, so the UI sees it come up promptly."""
        old = self._watchers.pop(slug, None)
        if old is not None:
            old.cancel()

        async def run() -> None:
            deadline = time.monotonic() + WATCH_SECONDS
            while time.monotonic() < deadline:
                await asyncio.sleep(1.0)
                if await self.refresh(slug, force=True) in until:
                    return

        task = asyncio.get_running_loop().create_task(run())
        self._watchers[slug] = task
        task.add_done_callback(
            lambda t, s=slug: self._watchers.pop(s, None) if self._watchers.get(s) is t else None
        )

    async def _poll_loop(self) -> None:
        while True:
            await asyncio.sleep(POLL_INTERVAL)
            try:
                if self.ctx.events.subscriber_count == 0:
                    continue  # nobody is watching; states refresh on demand
                now = time.monotonic()
                for row in self.ctx.db.q("SELECT slug FROM programs"):
                    slug = row["slug"]
                    state, at = self._desk.get(slug, ("", 0.0))
                    age = now - at
                    if age < DESKTOP_TTL or (state in ("stopped", "failed") and age < IDLE_RECHECK):
                        continue
                    await self.refresh(slug, force=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("desktop poll failed")

    # -- validation ------------------------------------------------------------------------------
    def _check_provider(self, value) -> int | None:
        if value is None or value == "":
            return None
        if isinstance(value, str) and value.isdigit() and len(value) < 12:
            value = int(value)   # form controls often send ids as strings
        if isinstance(value, bool) or not isinstance(value, int):
            raise ApiError(400, "provider_id must be an integer or null")
        if not self.ctx.db.one("SELECT id FROM providers WHERE id=?", (value,)):
            raise ApiError(400, "No such provider")
        return value

    @staticmethod
    def _check_color(value) -> str:
        if value not in serialize.PROGRAM_COLORS:
            raise ApiError(400, "color must be one of: " + ", ".join(serialize.PROGRAM_COLORS))
        return value

    @staticmethod
    def _check_mode(value) -> str:
        if value not in serialize.APPROVAL_MODES:
            raise ApiError(400, "approval_mode must be 'auto', 'ask' or 'outside'")
        return value

    @staticmethod
    def _stored_mode(mode: str) -> dict[str, object]:
        """The columns for a choice. An older version only knows the first one, and then asks for everything."""
        return {"approval_mode": "auto" if mode == "auto" else "ask", "outside_cards": 1 if mode == serialize.OUTSIDE else 0}

    @staticmethod
    def _check_template(value) -> dict | None:
        """Only the server itself says this (team_templates.py), so a mistake here is one in the code."""
        if value is None:
            return None
        if (not isinstance(value.get("team_id"), int) or not isinstance(value.get("lead"), (bool, int))
                or not all(isinstance(value.get(key), str) and value[key] for key in ("template", "variant", "role"))):
            raise ValueError("template needs team_id, template, variant, role and lead")
        return value

    @staticmethod
    def _check_model(data: dict) -> str | None:
        return as_str(data, "model", max_len=200) or None

    @staticmethod
    def _check_tools(value) -> list[str]:
        if not isinstance(value, list) or len(value) > 200:
            raise ApiError(400, "allowed_tools must be a list of tool names")
        out: list[str] = []
        for item in value:
            if not isinstance(item, str) or not _TOOL_NAME_RE.match(item):
                raise ApiError(400, "allowed_tools must be a list of tool names")
            if item in hostgpu.TOOLS:
                raise ApiError(400, "GPU tools cannot be allowed for good: the user is asked every time")
            if item not in out:
                out.append(item)
        return out

    def _unique_slug(self, name: str) -> str:
        base = slugify(name)
        taken = {r["slug"] for r in self.ctx.db.q("SELECT slug FROM programs")}
        if base not in taken:
            return base
        for n in range(2, 1000):
            suffix = f"-{n}"
            candidate = base[: _SLUG_MAX - len(suffix)].rstrip("-") + suffix
            if candidate not in taken:
                return candidate
        raise ApiError(409, "Could not derive a unique slug for that name")

    def _next_display(self) -> int:
        used = {r["display"] for r in self.ctx.db.q("SELECT display FROM programs")}
        n = DISPLAY_BASE
        while n in used:
            n += 1
        return n

    # -- create / update / delete ------------------------------------------------------------------
    async def create(self, data: dict, *, template: dict | None = None) -> ProgramDict:
        """``template``: for a program of a team template, {"team_id", "template", "variant", "role", "lead"}."""
        ctx = self.ctx
        template = self._check_template(template)
        name = as_str(data, "name", max_len=60, required=True)
        role = as_str(data, "role", max_len=400)
        provider_id = self._check_provider(data.get("provider_id"))
        model = self._check_model(data)
        mode = self._check_mode(data.get("approval_mode") or ("auto" if template is None else serialize.OUTSIDE))
        if template is not None and mode == "auto":
            raise ApiError(409, NEVER_AUTO, code="template_asks")
        stored_mode = self._stored_mode(mode)
        identity = data.get("identity")
        if identity is not None and not isinstance(identity, str):
            raise ApiError(400, "identity must be text")
        if identity and len(identity) > 200_000:
            raise ApiError(400, "identity is too long")
        max_steps = as_int(data, "max_steps", 80, 1, 1000)
        review = "pending" if as_bool(data, "brain_review") else "off"
        # Decided before the desktop first starts: gridctl writes it with the account.
        internet = as_bool(data, "allow_internet") if "allow_internet" in data else True

        async with self._create_lock:
            count = ctx.db.one("SELECT COUNT(*) AS n FROM programs")["n"]
            if count >= MAX_PROGRAMS:
                raise ApiError(409, f"The grid is full ({MAX_PROGRAMS} programs)")
            color = data.get("color") or serialize.PROGRAM_COLORS[count % len(serialize.PROGRAM_COLORS)]
            self._check_color(color)
            slug = self._unique_slug(name)
            display = self._next_display()
            # Files from before, for example of a database that was lost: a new program takes them over,
            # and one that cannot be created must not take them along.
            had_files = os.path.lexists(ctx.brain.data_dir / "programs" / slug)
            now = serialize.now_iso()
            with ctx.db.tx():
                program_id = ctx.db.x(
                    "INSERT INTO programs(slug, name, role, color, provider_id, model, approval_mode, allowed_tools, "
                    "allow_sudo, allow_internet, max_steps, display, paused, created_at, last_activity_at, "
                    "brain_review, outside_cards, position) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,(SELECT COALESCE(MAX(position), 0) + 1 FROM programs))",
                    (slug, name, role, color, provider_id, model, stored_mode["approval_mode"], "[]", 0, 1 if internet else 0,
                     max_steps, display, 0, now, now, review, stored_mode["outside_cards"]),
                )
                teams.add_program(ctx.db, program_id, slug, now)
                # An older version may have given this id out before, and deleted that program.
                self._forget_template(program_id)
                if template is not None:
                    ctx.db.x("INSERT INTO team_template_programs(program_id, slug, created_at, team_id, template, variant, role, lead) "
                             "VALUES(?,?,?,?,?,?,?,?)", (program_id, slug, now, template["team_id"], template["template"],
                                                         template["variant"], template["role"], int(bool(template["lead"]))))
            self._desk[slug] = ("starting", time.monotonic())
            created: dict = {}
            try:
                extra = () if internet else ("off",)
                with self._access_changes(slug):
                    created = await ctx.gridctl.run("program-create", slug, str(display), *extra) or {}
            except BaseException as exc:
                if template is not None and isinstance(exc, asyncio.CancelledError):
                    # The server ends, and root may still finish the account. Its row stays, so that the next start
                    # finds it and removes both (team_templates.py); otherwise nobody would know the account.
                    raise
                # It was in the list while its desktop was being made, so the user may have given it
                # messages, MCP servers or a place in a unit. The id goes to the next program.
                self._delete_rows(program_id)
                self._remove_brain(program_id, slug, keep_files=had_files)
                ctx.events.publish("program.deleted", {"id": program_id})
                teams.refresh(ctx)
                self._desk.pop(slug, None)
                if isinstance(exc, GridctlError):
                    ctx.audit.log("system", "program.create_failed", {"slug": slug, "error": str(exc)})
                    try:
                        await ctx.runtime.program_deleted(program_id)      # a run would go on writing
                    except Exception:
                        log.exception("runtime.program_deleted(%s) failed", program_id)
                    # A half-created program (Linux user + conf) would keep its display number
                    # reserved in gridctl while the server hands the same number to the next
                    # program. Roll it back, unless gridctl refused because the name/display
                    # already belongs to something we did not just create, or was not asked at all.
                    if not isinstance(exc, GridctlBusy) and not any(
                            w in str(exc) for w in ("already", "not a Cybertron program", "invalid")):
                        try:
                            await ctx.gridctl.run("program-delete", slug)
                        except GridctlError as cleanup_exc:
                            log.warning("rollback of %s failed: %s", slug, cleanup_exc)
                    raise ApiError(exc.status, f"Could not create the desktop: {exc}")
                raise
        try:
            ctx.brain.seed_program(program_id, name, role, identity)
        except Exception:
            log.exception("could not seed brain for %s", slug)
        ctx.audit.log("user", "program.create", {"id": program_id, "slug": slug, "name": name, "display": display,
                                             "internet": "on" if internet else "off"})
        warning = str(created.get("warning") or "")[:400] if isinstance(created, dict) else ""
        if warning:
            # The program exists and is isolated, but something cosmetic did not apply (gridctl
            # fails the whole command for anything that matters, e.g. firewall rules).
            log.warning("program-create %s: %s", slug, warning)
            ctx.audit.log("system", "program.create_warning", {"slug": slug, "warning": warning})
        await self._deliver_shared_env(program_id, slug)
        if self.row(program_id) is None:
            raise ApiError(404, "The program was deleted while it was being made")
        self._watch(slug)
        self.publish(program_id)
        program = self.get(program_id)
        if warning and program is not None:
            program["warning"] = warning        # only in the reply to the create request
        return program

    def _forget_template(self, program_id: int) -> None:
        for table in ("team_template_programs", "team_template_files"):
            self.ctx.db.x(f"DELETE FROM {table} WHERE program_id=?", (program_id,))

    async def _deliver_shared_env(self, program_id: int, slug: str) -> None:
        """A new program starts with an empty env file; the variables of the shared resources
        belong in it from the start. A failure is not fatal: it is retried with the next
        resource change (``ctx.env_dirty``)."""
        ctx = self.ctx
        from . import api_resources     # late: api modules import this one's helpers

        try:
            if not api_resources.program_env_text(ctx, program_id):
                return
            await api_resources.sync_program_env(ctx, {"id": program_id, "slug": slug})
        except GridctlError as exc:             # (it is marked as not written)
            log.warning("could not write the shared resource variables for %s: %s", slug, exc)
            ctx.audit.log("system", "resources.env_failed", {"slug": slug, "error": str(exc)})
        except Exception:
            log.exception("delivering shared resource variables to %s failed", slug)

    async def _stop_mcp(self, program_id: int, slug: str) -> None:
        """End the program's MCP sessions and stdio servers (its desktop is going away)."""
        manager = getattr(self.ctx, "mcp", None)
        if manager is None:
            return
        try:
            await manager.stop_program(program_id, slug)
        except Exception:
            log.exception("stopping MCP servers of %s failed", slug)

    def require_same(self, row: dict) -> None:
        """For after a wait: 404 if the program of ``row`` is gone. Its id may belong to another one by now."""
        now = self.row(row["id"])
        if now is None or (now["slug"], now["created_at"]) != (row["slug"], row["created_at"]):
            raise ApiError(404, "No such program")

    @contextlib.asynccontextmanager
    async def _one_at_a_time(self, what: str, row: dict):
        """Two of the same kind wait for each other. 404 if the program went away during the wait."""
        async with self._locks.setdefault((what, row["id"]), asyncio.Lock()):
            self.require_same(row)
            yield

    async def update(self, program_id: int, data: dict) -> ProgramDict:
        row = self.row(program_id)
        if row is None:
            raise ApiError(404, "No such program")
        if not any(key in data for key in ("allow_sudo", "allow_internet", "local_network", "approval_mode")):
            return await self._update(row, data)        # a pause does not wait for the VM
        # "off" sent while "on" is still under way must see what "on" did, or it is no change. The choice for
        # approvals can wait for the desktop too (_desktop_off).
        async with self._one_at_a_time("access", row):
            refuse_while_frozen(self.ctx)       # an upgrade may have got that far during the wait
            return await self._update(self.row(program_id), data)

    async def _update(self, row: dict, data: dict) -> ProgramDict:
        program_id, slug = row["id"], row["slug"]
        changes: dict[str, object] = {}
        if "name" in data:
            changes["name"] = as_str(data, "name", max_len=60, required=True)
        if "role" in data:
            changes["role"] = as_str(data, "role", max_len=400)
        if "color" in data:
            changes["color"] = self._check_color(data["color"])
        if "provider_id" in data:
            changes["provider_id"] = self._check_provider(data["provider_id"])
        if "model" in data:
            changes["model"] = self._check_model(data)
        mode = before = serialize.approval_mode(row)
        if "approval_mode" in data:
            mode = self._check_mode(data["approval_mode"])
            if mode == "auto" and outside.template_row(self.ctx.db, program_id) is not None:
                raise ApiError(409, NEVER_AUTO, code="template_asks")
            if mode != before:
                changes.update(self._stored_mode(mode))
        if "allowed_tools" in data:
            changes["allowed_tools"] = serialize.dumps(self._check_tools(data["allowed_tools"]))
        if mode == serialize.OUTSIDE:
            # Only opening pages can be always allowed there. The rest goes, and does not come back with another choice.
            tools = serialize.loads(changes.get("allowed_tools", row.get("allowed_tools")), [])
            if outside.kept_tools(tools) != tools:
                changes["allowed_tools"] = serialize.dumps(outside.kept_tools(tools))
        if "max_steps" in data:
            changes["max_steps"] = as_int(data, "max_steps", 80, 1, 1000)
        if "allow_sudo" in data:
            changes["allow_sudo"] = 1 if as_bool(data, "allow_sudo") else 0
        if "allow_internet" in data:
            changes["allow_internet"] = 1 if as_bool(data, "allow_internet") else 0
        if "host_gpu_tools" in data:
            changes["host_gpu_tools"] = 1 if as_bool(data, "host_gpu_tools") else 0
        network = None
        if "local_network" in data:
            try:
                network = localnet.clean_list(data["local_network"], (server_port(),))
            except localnet.LocalNetError as exc:
                raise ApiError(400, f"Local network access: {exc}")
            if network == serialize.local_network(row) and (slug, "local_network") not in self._unsure:
                network = None
        paused = as_bool(data, "paused") if "paused" in data else None      # before anything is stored
        if paused is False:
            self._refuse_resume(program_id)
        changes = {k: v for k, v in changes.items() if row.get(k) != v or (slug, k) in self._unsure}
        if changes.get("host_gpu_tools") == 0 and not row.get("host_gpu_tools"):
            del changes["host_gpu_tools"]       # NULL is off, too
        unsure = set(self._unsure)
        opens = (mode != "auto" and serialize.OUTSIDE in (mode, before) and not outside.reaches_out(row)
                 and bool(changes.get("allow_sudo") or changes.get("allow_internet") or network))
        # Opened later, as "ask", nobody would know any more that something was started without a card.
        leaves = mode == "ask" and before == serialize.OUTSIDE and not outside.reaches_out(row)
        try:
            if changes.get("outside_cards"):        # first the cards, then what they are for
                self._store_fields(row, {k: changes.pop(k) for k in ("approval_mode", "outside_cards", "allowed_tools") if k in changes})
            with self._access_changes(slug):
                async with self._desktop_off(row, *((NETWORK_OPENED, NETWORK_OPENED_OFF) if opens else (CARDS_LEFT, "") if leaves else ("", ""))):
                    await self._store_changes(row, changes, network)
            if paused is not None:
                await self.set_paused(program_id, paused)
        finally:
            self.publish(program_id)        # also when a step failed: the ones before it are stored
            if unsure != self._unsure:
                teams.refresh(self.ctx)     # its messages wait now, or no longer
            if "allow_sudo" in changes:
                self._gpu_looks_again()
        program = self.get(program_id)
        if program is None:                 # deleted while this was waiting
            raise ApiError(404, "No such program")
        return program

    @contextlib.asynccontextmanager
    async def _desktop_off(self, row: dict, notice: str, notice_off: str):
        """A program that asks before anything leaves gets a way out, or another choice. While it had no way out, nothing
        it ran needed a card, and a command that is still running could use one later. So the desktop, and with it every
        process of the program, ends before the firewall opens. What is in its files stays, and the notices say so:
        ``notice`` after a restart, ``notice_off`` when the desktop was off. No ``notice``: nothing to do."""
        if not notice:
            yield
            return
        was_off = await self.refresh(row["slug"], force=True) == "stopped"
        if not was_off:
            await self.desktop_action(row["id"], "stop")        # when that fails, nothing is opened
        self.require_same(row)
        done = False
        try:
            refuse_while_frozen(self.ctx)       # an upgrade may have got that far during the wait
            yield
            done = True
        finally:
            now = self.row(row["id"])
            if now is not None and (now["slug"], now["created_at"]) == (row["slug"], row["created_at"]):
                # Of several changes the first can have opened it before the next one failed.
                if done or (notice_off and (outside.reaches_out(now) or any(slug == row["slug"] for slug, _ in self._unsure))):
                    text = notice_off if was_off else notice
                    if text:
                        self.ctx.runtime.add_notice(row["id"], text)
                if not was_off:
                    try:
                        await self.desktop_action(row["id"], "start")
                    except Exception:       # what was changed stays, and the page shows that the desktop is off
                        log.warning("the desktop of %s did not start again after a change of its access", row["slug"], exc_info=True)

    def _store_fields(self, row: dict, values: dict[str, object]) -> None:
        self.require_same(row)              # it can be gone after the wait for gridctl
        assert all(k in EDITABLE for k in values)
        self.ctx.db.x("UPDATE programs SET %s WHERE id=?" % ", ".join(f"{k}=?" for k in values), (*values.values(), row["id"]))
        fields = {"approval_mode" if k == "outside_cards" else k for k in values}
        self.ctx.audit.log("user", "program.update", {"slug": row["slug"], "fields": sorted(fields)})

    async def _store_changes(self, row: dict, changes: dict[str, object], network: list[str] | None) -> None:
        ctx, slug = self.ctx, row["slug"]

        async def run(key: str, what: str, cmd: str, *args: str, **options) -> None:
            # After a timeout root may go on with it. So until one ends well, the next request for this
            # goes to gridctl in any case, also when it asks for what the row says.
            self._unsure.add((slug, key))
            try:
                await ctx.gridctl.run(cmd, slug, *args, **options)
            except GridctlError as exc:
                self.require_same(row)          # gridctl does not know a program that was deleted
                if key == "allow_sudo" and "Use GPU is on" in str(exc):
                    self._unsure.discard((slug, key))
                    raise ApiError(409, GPU_IS_ON, code="gpu_bridge_on")
                if key == "allow_sudo" and "sudo is locked on this computer" in str(exc):
                    self._unsure.discard((slug, key))       # refused before anything was done
                    raise ApiError(403, "Sudo is locked on this computer.")
                raise ApiError(exc.status, f"Could not change {what} access: {exc}")
            self._unsure.discard((slug, key))

        def store(values: dict[str, object]) -> None:
            self.require_same(row)              # it can be gone after the wait for gridctl
            ctx.db.x("UPDATE programs SET %s WHERE id=?" % ", ".join(f"{k}=?" for k in values), (*values.values(), row["id"]))

        # Privilege changes go to gridctl first; the row only changes if they took effect.
        for key, what in (("allow_sudo", "sudo"), ("allow_internet", "internet")):
            if key in changes:
                state = "on" if changes[key] else "off"
                if (key, state) == ("allow_sudo", "on"):
                    await self._end_gpu(slug)
                await run(key, what, "program-" + what, state)
                store({key: changes[key]})
                ctx.audit.log("user", f"program.{key}", {"slug": slug, "value": state})
        if network is not None:
            await run("local_network", "local network", "program-localnet", stdin="".join(e + "\n" for e in network))
            store({"local_network": serialize.dumps(network) if network else None})
            ctx.audit.log("user", "program.local_network", {"slug": slug, "from": serialize.local_network(row),
                                                         "to": network})
        rest = {k: v for k, v in changes.items() if k not in ("allow_sudo", "allow_internet")}
        if rest:
            self._store_fields(row, rest)
            if "host_gpu_tools" in rest:
                ctx.audit.log("user", "program.host_gpu_tools", {"slug": slug, "value": "on" if rest["host_gpu_tools"] else "off"})
                if not rest["host_gpu_tools"] and (ender := getattr(ctx.runtime, "expire_gpu_approvals", None)) is not None:
                    ender(row["id"])

    async def _end_gpu(self, slug: str) -> None:
        """Before a program gets sudo, or starts with it (gpu.py). Raises when it is not safe to go on."""
        gpu = getattr(self.ctx, "gpu", None)
        if gpu is not None:
            await gpu.before_sudo(slug)

    def _gpu_looks_again(self) -> None:
        gpu = getattr(self.ctx, "gpu", None)
        if gpu is not None:
            gpu.look_again()

    # -- what the VM says about access -------------------------------------------------------------
    @contextlib.contextmanager
    def _access_changes(self, slug: str):
        """While this is open, and for a status that was asked for before it, what gridctl says about
        the program's access can be older or newer than the row."""
        self._changing.append(slug)
        self._change_count += 1
        self._access_seen.pop(slug, None)
        try:
            yield
        except (ApiError, GridctlError):
            self._fw_checked.pop(slug, None)    # it can have taken effect all the same: ask at the next look
            raise
        finally:
            self._changing.remove(slug)
            self._change_count += 1

    async def _program_status(self, slug: str) -> tuple[dict | None, bool]:
        """(``gridctl program-status`` or None when it fails, whether the row had to be corrected)"""
        count = self._change_count
        try:
            st = await self.ctx.gridctl.run("program-status", slug)
        except GridctlError as exc:
            log.warning("program-status %s: %s", slug, exc)
            return None, False
        (self._no_firewall.add if st.get("firewall") == "missing" else self._no_firewall.discard)(slug)
        if slug in self._changing or count != self._change_count:
            return st, False
        corrected = self._correct_access(slug, st)
        self._access_seen[slug] = time.monotonic()
        return st, corrected

    async def access_is_known(self, program_id: int, running: bool = False) -> bool:
        """Before a message is delivered: has the VM said within the last minute what this program can get at,
        and is that what the row says? Who may write to whom depends on it, and a page that looks at
        the program need not be open. ``running``: is its desktop up, too?"""
        row = self.row(program_id)
        if row is None or (running and await self.refresh(row["slug"]) != "running"):
            return False
        slug = row["slug"]
        if not self._seen_lately(slug):
            _, corrected = await self._program_status(slug)
            if corrected:
                self.publish(program_id)        # which also closes the links that no longer fit
        return self.access_is_certain(program_id)

    async def cut_off(self, program_id: int) -> bool:
        """Before a call without an approval card: is it certain that nothing on this program's computer gets out?
        The row alone does not say so: a command that failed can have opened the firewall all the same, and
        its rules can be missing. In doubt: no."""
        row = self.row(program_id)
        if row is None or outside.reaches_out(row):
            return False
        if not self._seen_lately(row["slug"]):
            _, corrected = await self._program_status(row["slug"])
            if corrected:
                self.publish(program_id)
            row = self.row(program_id)
        return (row is not None and not outside.reaches_out(row) and self._seen_lately(row["slug"])
                and row["slug"] not in self._changing and row["slug"] not in self._no_firewall
                and not any(slug == row["slug"] for slug, _ in self._unsure))

    def _seen_lately(self, slug: str) -> bool:
        # A simulation has no VM to ask.
        return getattr(self.ctx.gridctl, "fake", False) or time.monotonic() - self._access_seen.get(slug, -ACCESS_TTL) < ACCESS_TTL

    def access_is_certain(self, program_id: int) -> bool:
        """The same without asking the VM, so that nothing can happen between the answer and what follows."""
        row = self.row(program_id)
        return (row is not None and self._seen_lately(row["slug"]) and row["slug"] not in self._changing
                and program_id not in getattr(self.ctx, "env_writing", ()) and program_id not in self.unclear_access())

    def unclear_access(self) -> dict[int, str]:
        """``{program: "access" | "environment"}``: a command that changes what it can get at has failed or run
        into its timeout, and may have taken effect all the same. Until the user has made that change again,
        nobody can say what the program can get at, and it takes no part in messages. Not while an env file is
        being written and nothing has failed yet."""
        writing = getattr(self.ctx, "env_writing", {})
        out = {p: "environment" for p in getattr(self.ctx, "env_dirty", ()) if p not in writing or writing[p].failed}
        slugs = {slug for slug, _ in self._unsure}
        for slug in slugs:
            row = self.ctx.db.one("SELECT id FROM programs WHERE slug=?", (slug,))
            if row is not None:
                out[row["id"]] = "access"
        return out

    def _correct_access(self, slug: str, st: dict) -> bool:
        """A command that ran into its timeout can still finish on the VM. The row then says "no sudo"
        about a program that has it, and nobody can switch it off, because nothing would change. What
        the VM says counts: for the page, and for who may send messages to whom."""
        row = self.ctx.db.one("SELECT id, allow_sudo, allow_internet, local_network FROM programs WHERE slug=?", (slug,))
        if row is None or maintenance(self.ctx):        # not now: the next look at the program corrects it
            return False
        # A program with sudo is root on the VM and could have made this up, to be linked with others as
        # one that can do less. So about such a one only "more" is believed. Nothing is lost by it:
        # switching off what the row says is on is a change, and gets to gridctl.
        believed = not row["allow_sudo"] and st.get("sudo") != "on"
        found: dict[str, object] = {}
        # gridctl writes the other two into its own file first and then loads the rules: not true before that.
        loaded = st.get("firewall") != "missing"
        for key in ("allow_sudo", "allow_internet") if loaded else ("allow_sudo",):
            value = {"on": 1, "off": 0}.get(str(st.get(key[len("allow_"):])))
            if value is not None and bool(row[key]) != bool(value) and (value or believed):
                found[key] = value
        if loaded and "localnet" in st:
            with contextlib.suppress(localnet.LocalNetError):
                stored = serialize.local_network(row)
                network = localnet.clean_list(st["localnet"], (server_port(),))
                if not believed:
                    network = localnet.clean_list(stored + network, (server_port(),))       # not without end
                if network != stored:
                    found["local_network"] = serialize.dumps(network) if network else None
        if not found:
            return False
        self.ctx.db.x("UPDATE programs SET %s WHERE id=?" % ", ".join(f"{k}=?" for k in found), (*found.values(), row["id"]))
        self.ctx.audit.log("system", "program.access_corrected", {
            "slug": slug, "from": {k: row[k] for k in found}, "to": found})
        log.warning("the access of %s was not what the VM says; corrected: %s", slug, ", ".join(sorted(found)))
        gpu = getattr(self.ctx, "gpu", None)
        if found.get("allow_sudo") and gpu is not None:
            gpu.later(gpu.sudo_found(slug))
        return True

    def reorder(self, order) -> list[ProgramDict]:
        """Store a new order of the program list. ``order`` must name every program exactly once
        (400 when it is not a list of ids, 409 when it is not the current set: a program was
        added or removed meanwhile). Positions become 1..n in one transaction; every client
        learns the order from ``programs.reordered``. Returns the programs in the new order."""
        if (not isinstance(order, list) or len(order) > MAX_PROGRAMS * 4
                or any(isinstance(i, bool) or not isinstance(i, int) for i in order)):
            raise ApiError(400, "order must be a list of program ids")
        if len(set(order)) != len(order):
            raise ApiError(400, "order names a program more than once")
        db = self.ctx.db
        with db.tx():
            rows = db.q(f"SELECT id, slug, position FROM programs {ORDER_BY}")
            if {r["id"] for r in rows} != set(order):
                raise ApiError(409, "The list of programs has changed meanwhile; reload and try again")
            before = [r["id"] for r in rows]
            positions = {r["id"]: r["position"] for r in rows}
            changed = before != order or any(positions[i] != n for n, i in enumerate(order, start=1))
            if changed:
                for n, program_id in enumerate(order, start=1):
                    if positions[program_id] != n:
                        db.x("UPDATE programs SET position=? WHERE id=?", (n, program_id))
        if before != order:
            slugs = {r["id"]: r["slug"] for r in rows}
            self.ctx.audit.log("user", "program.reorder", {"order": [slugs[i] for i in order]})
        if changed:
            self.ctx.events.publish("programs.reordered", {"order": list(order)})
        return self.list()

    # -- picture (SPEC Deviations "Program picture") ------------------------------------------------
    def set_avatar(self, program_id: int, data: bytes) -> ProgramDict:
        """Store ``data`` as the program's picture after checking it by content (PNG, JPEG or
        WebP, at most AVATAR_MAX_BYTES and AVATAR_MAX_SIDE px a side). Raises ApiError 400/413."""
        info = check_avatar(data)
        version = avatar_version(data)
        db = self.ctx.db
        with db.tx():
            row = self.row(program_id)
            if row is None:
                raise ApiError(404, "No such program")
            db.x("INSERT OR REPLACE INTO program_avatars(program_id, mime, data, version, updated_at) VALUES(?,?,?,?,?)",
                 (program_id, info.mime, bytes(data), version, serialize.now_iso()))
            db.x("UPDATE programs SET avatar_version=? WHERE id=?", (version, program_id))
        self.ctx.audit.log("user", "program.avatar", {"slug": row["slug"], "mime": info.mime, "size": info.size,
                                                  "width": info.width, "height": info.height})
        self.publish(program_id)
        return self.get(program_id)

    def remove_avatar(self, program_id: int) -> ProgramDict:
        """Drop the program's picture (the UI shows the initials again). Removing none is a no-op."""
        db = self.ctx.db
        with db.tx():
            row = self.row(program_id)
            if row is None:
                raise ApiError(404, "No such program")
            gone = db.x("DELETE FROM program_avatars WHERE program_id=?", (program_id,))
            db.x("UPDATE programs SET avatar_version=NULL WHERE id=? AND avatar_version IS NOT NULL", (program_id,))
        if gone or row.get("avatar_version"):
            self.ctx.audit.log("user", "program.avatar_remove", {"slug": row["slug"]})
            self.publish(program_id)
        return self.get(program_id)

    async def set_paused(self, program_id: int, paused: bool) -> None:
        ctx = self.ctx
        row = self.row(program_id)
        if row is None:
            raise ApiError(404, "No such program")
        if not paused:
            self._refuse_resume(program_id)
        elif teams.covering(ctx.db, program_id):
            # It is paused already, with its unit. This is about afterwards: it then stays paused.
            ctx.db.x("UPDATE team_programs SET own_paused=1 WHERE program_id=?", (program_id,))
            ctx.audit.log("user", "program.pause", {"slug": row["slug"], "also_after_the_unit": True})
            self.publish(program_id)
            return
        await runtime_call(ctx.runtime.set_paused(program_id, paused), "pause")
        # The runtime normally records this itself; make sure the row agrees either way.
        ctx.db.x("UPDATE programs SET paused=? WHERE id=? AND paused IS NOT ?", (1 if paused else 0, program_id, 1 if paused else 0))
        ctx.audit.log("user", "program.pause" if paused else "program.resume", {"slug": row["slug"]})
        self.publish(program_id)

    def _refuse_resume(self, program_id: int) -> None:
        units = teams.covering(self.ctx.db, program_id)
        if units:
            raise ApiError(409, "This program is paused together with %s. Resume the unit, or take the program out of it."
                           % " and ".join('the unit "%s"' % name for name in units), code="covered_by_unit")

    def _delete_rows(self, program_id: int) -> None:
        """Everything the database holds about a program, in one transaction."""
        db = self.ctx.db
        # Whoever waits for an answer from this program is told in the same transaction.
        with self._messages.change() if self._messages is not None else db.tx():
            for table in ("message_images", "messages", "history", "runs", "approvals", "resources", "routines",
                          "program_avatars"):
                db.x(f"DELETE FROM {table} WHERE program_id=?", (program_id,))
            db.x("DELETE FROM programs WHERE id=?", (program_id,))
            # Out of every "Shared with" list in the same transaction: the id may be given to
            # the next program created, which must not inherit this one's shared items.
            audience.remove_program(db, program_id)
            # Out of every unit, rule and confirmation, for the same reason.
            teams.remove_program(db, program_id)
            code_store.remove_program(db, program_id)
            self._forget_template(program_id)
        env_file = getattr(self.ctx, "env_writing", {}).get(program_id)
        if env_file is not None:                # somebody is writing it: the next program starts with an empty one
            env_file.text, env_file.failed = "", False

    def _remove_brain(self, program_id: int, slug: str, keep_files: bool = False) -> None:
        try:
            self.ctx.brain.remove_program(program_id, "" if keep_files else slug)       # no slug: only the rows
        except Exception:
            log.exception("could not remove brain of %s", slug)

    async def delete(self, program_id: int) -> None:
        row = self.row(program_id)
        if row is None:
            raise ApiError(404, "No such program")
        async with self._one_at_a_time("delete", row):
            await self._delete(row)

    async def _delete(self, row: dict) -> None:
        ctx, program_id, slug = self.ctx, row["id"], row["slug"]
        # Before anything is awaited: the row still exists while the runtime and the desktop are
        # torn down, and a first-start brain review still owed must not start a run on it.
        watcher = self._watchers.pop(slug, None)
        if watcher is not None:
            watcher.cancel()
        review = getattr(ctx, "review", None)
        if review is not None:
            review.forget(program_id)
        code = getattr(ctx, "code", None)
        if code is not None:
            code.leaving.add(program_id)
        try:
            await self._take_down(row, review)
        finally:
            if code is not None:
                code.leaving.discard(program_id)
            if self._messages is not None:
                self._messages.stays(program_id)        # gone, or it lives on and is held

    async def _take_down(self, row: dict, review) -> None:
        ctx, program_id, slug = self.ctx, row["id"], row["slug"]
        if self._messages is not None:
            try:
                self._messages.leaving(program_id)      # nothing may start it again from here on
            except Exception:
                log.exception("the messages of %s could not be ended; the delete goes on", slug)
        try:
            await ctx.runtime.program_deleted(program_id)
        except Exception:
            log.exception("runtime.program_deleted(%s) failed", program_id)
        await self._stop_mcp(program_id, slug)
        gpu = getattr(ctx, "gpu", None)
        if gpu is not None:
            await gpu.cancel_all(slug)
        vnc = getattr(ctx, "vnc", None)
        if vnc is not None:
            await vnc.close_program(program_id)

        def require_same() -> None:
            # It was still being made, and that failed: another one can have its id, and its name.
            try:
                self.require_same(row)
            except ApiError:
                if review is not None:
                    review.unforget(program_id)
                raise
        require_same()
        try:
            with self._access_changes(slug):        # it takes sudo away first; no news, the program goes
                await ctx.gridctl.run("program-delete", slug)
        except GridctlError as exc:
            require_same()
            ctx.audit.log("system", "program.delete_failed", {"slug": slug, "error": str(exc)})
            self._desk.pop(slug, None)
            if review is not None:
                # The program lives on: a review it is still owed can happen after all.
                review.unforget(program_id)
                if review.state(program_id) == "pending":
                    self._watch(slug)
            raise ApiError(exc.status, f"Could not remove the desktop: {exc}")
        require_same()
        watcher = self._watchers.pop(slug, None)       # a desktop action during the delete
        if watcher is not None:
            watcher.cancel()
        self._delete_rows(program_id)
        if review is not None:
            review.forget(program_id)       # anything registered during the awaits above
            review.unforget(program_id)     # the row is gone; the id may be reused by a new program
        self._remove_brain(program_id, slug)
        self._desk.pop(slug, None)
        self._alerts.pop(slug, None)
        self._fw_checked.pop(slug, None)
        self._access_seen.pop(slug, None)
        self._no_firewall.discard(slug)
        self._unsure = {entry for entry in self._unsure if entry[0] != slug}
        self._shots.pop(program_id, None)
        self._shot_locks.pop(program_id, None)
        getattr(ctx, "env_dirty", set()).discard(program_id)
        with contextlib.suppress(Exception):
            await ctx.programd.forget(slug)
        ctx.audit.log("user", "program.delete", {"id": program_id, "slug": slug, "name": row["name"]})
        ctx.events.publish("program.deleted", {"id": program_id})
        teams.refresh(ctx)

    # -- desktop -----------------------------------------------------------------------------------
    async def desktop_action(self, program_id: int, action: str) -> ProgramDict:
        ctx = self.ctx
        row = self.row(program_id)
        if row is None:
            raise ApiError(404, "No such program")
        if action not in ("start", "stop", "restart"):
            raise ApiError(400, "action must be start, stop or restart")
        if action == "stop" and self._messages is not None:
            # So that the run which ends now does not count as stopped by the user: what it was doing for
            # other programs goes on once the desktop is back.
            self._messages.desktop_stopping(program_id)
            try:
                return await self._desktop_action(row, action)
            finally:
                self._messages.desktop_back(program_id)
        return await self._desktop_action(row, action)

    async def _desktop_action(self, row: dict, action: str) -> ProgramDict:
        ctx, program_id, slug = self.ctx, row["id"], row["slug"]
        if action == "stop":
            # A run cannot continue without its desktop.
            try:
                await ctx.runtime.stop(program_id)
            except Exception:
                log.exception("runtime.stop(%s) failed", program_id)
        if action != "start":
            await self._stop_mcp(program_id, slug)
        vnc = getattr(ctx, "vnc", None)
        if vnc is not None and action != "start":
            await vnc.close_program(program_id)
        if action != "stop" and (row.get("allow_sudo") or (slug, "allow_sudo") in self._unsure):
            await self._end_gpu(slug)
        try:
            await ctx.gridctl.run(f"desktop-{action}", slug)
        except GridctlError as exc:
            ctx.audit.log("system", "desktop.action_failed", {"slug": slug, "action": action, "error": str(exc)})
            await self.refresh(slug, force=True)
            if "Use GPU is on" in str(exc):
                raise ApiError(409, GPU_IS_ON, code="gpu_bridge_on")
            raise ApiError(502, f"Could not {action} the desktop: {exc}")
        self._shots.pop(program_id, None)
        ctx.audit.log("user", f"desktop.{action}", {"slug": slug})
        if action == "stop":
            self._set_desktop(slug, "stopped")
            self._watch(slug, until=("stopped", "failed"))
        else:
            if action == "restart" or self._desk.get(slug, ("", 0))[0] != "running":
                self._set_desktop(slug, "starting")
            self._watch(slug)
        self.publish(program_id)
        self._gpu_looks_again()
        return self.get(program_id)

    async def screenshot(self, program_id: int, slug: str) -> tuple[bytes, str]:
        """Thumbnail of the program's desktop, cached for 2 s. Raises ApiError(503) if unavailable."""
        cached = self._shots.get(program_id)
        if cached and time.monotonic() - cached[0] < SCREENSHOT_TTL:
            return cached[1], cached[2]
        lock = self._shot_locks.setdefault(program_id, asyncio.Lock())
        async with lock:
            cached = self._shots.get(program_id)
            if cached and time.monotonic() - cached[0] < SCREENSHOT_TTL:
                return cached[1], cached[2]
            try:
                data = await self.ctx.programd.screenshot(slug, 640)
            except (ProgramdError, asyncio.TimeoutError) as exc:
                raise ApiError(503, f"Desktop is not available: {exc}")
            mime = image_mime(data)
            if not mime.startswith("image/"):
                raise ApiError(502, "The desktop returned an invalid screenshot")
            self._shots[program_id] = (time.monotonic(), data, mime)
            return data, mime
