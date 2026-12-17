"""Browser tools over raw CDP: launch/attach, tabs, snapshot, click, type, keys, scroll."""

from __future__ import annotations

import asyncio
import contextlib
import glob
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import aiohttp

from cybertron_common.toolspecs import BROWSER_WAIT_MAX

from . import page_js
from .cdp import CDPClosed, CDPConnection, CDPError, CDPTimeout
from .config import Config
from .result import ToolError, ToolResult

log = logging.getLogger("programd.browser")

MAX_ELEMENTS = 150
MAX_TEXT = 6000
SNAPSHOT_BUDGET = 15000
ELEMENT_LINE_MAX = 220
LAUNCH_WAIT_S = 45
LOAD_TIMEOUT_S = 20
SETTLE_AFTER_ACTION_S = 10
NET_QUIET_S = 0.4
QUIET_CAP_S = 2.5
EVAL_TIMEOUT_S = 15

# Signatures of Chromium refusing to start because it cannot build its sandbox (Ubuntu 24.04:
# AppArmor restricts unprivileged user namespaces for binaries without a profile).
_SANDBOX_FAIL_RE = re.compile(
    r"no usable sandbox|zygote_host_impl|sandbox_linux|setuid_sandbox|setuid sandbox|"
    r"apparmor-userns|namespace sandbox|--no-sandbox", re.I)
_NO_SANDBOX_FLAGS = ("--no-sandbox", "--disable-setuid-sandbox", "--disable-namespace-sandbox",
                     "--no-zygote-sandbox")
_WS_PATH_RE = re.compile(r"^/devtools/browser/[A-Za-z0-9_-]{1,128}$")
SANDBOX_NOTE = ("SECURITY: the browser is running WITHOUT its sandbox (--no-sandbox). A malicious "
                "page that exploits the browser gets this program's full account. Tell the user; the "
                "machine's operator should fix the sandbox (re-run Cybertron provisioning).")
CHOOSER_NOTE = ("The page opened a file chooser (it was intercepted: no dialog is on the screen). "
                "To upload, call browser_type with the ref of the element you just clicked and "
                "the path of the file as text (one path per line for several files). Any other "
                "click dismisses the chooser.")


class PortSquatted(ToolError):
    """The CDP port is held by a listener that is not this program's own."""


_V4_LOOPBACK = ("0100007F", "7F000001")           # 127.0.0.1 as /proc prints it (little/big endian)
_V6_MAPPED = ("0000000000000000FFFF0000", "00000000000000000000FFFF")


def listener_uids(port: int, proc_net: str = "/proc/net") -> list[int] | None:
    """Owner uids of the listening TCP sockets that would receive a connection to
    127.0.0.1:<port>, read from /proc/net/tcp{,6}. [] = nobody listens. None = cannot tell
    (no /proc/net: not Linux).

    A socket bound to 127.0.0.1 itself wins over wildcard binds, exactly as in the kernel's
    lookup; a foreign wildcard listener can only coexist with it as an IPv6-only socket, which
    never sees IPv4 loopback traffic. [::1] and other addresses are irrelevant for the same
    reason."""
    exact: list[int] = []
    wild: list[int] = []
    seen = False
    for name in ("tcp", "tcp6"):
        try:
            with open(os.path.join(proc_net, name), "r", encoding="ascii", errors="replace") as fh:
                lines = fh.read().splitlines()[1:]
        except FileNotFoundError:
            continue                              # tcp6 is absent when IPv6 is disabled
        except OSError:
            return None
        seen = True
        for line in lines:
            f = line.split()
            if len(f) < 8 or f[3] != "0A":        # 0A = TCP_LISTEN
                continue
            addr, _, hex_port = f[1].rpartition(":")
            try:
                if int(hex_port, 16) != port:
                    continue
                uid = int(f[7])
            except ValueError:
                continue
            addr = addr.upper()
            if len(addr) == 32:
                if addr[:24] in _V6_MAPPED:       # ::ffff:a.b.c.d
                    addr = addr[24:]
                elif addr == "0" * 32:            # [::] (dual-stack unless IPV6_V6ONLY)
                    wild.append(uid)
                    continue
                else:
                    continue
            if addr in _V4_LOOPBACK:
                exact.append(uid)
            elif addr == "00000000":
                wild.append(uid)
    if not seen:
        return None
    return exact or wild


def own_browser_cmdlines(port: int, proc: str = "/proc") -> list[list[str]]:
    """Command lines of this uid's browser main processes that carry our
    --remote-debugging-port (Linux /proc; [] elsewhere or when none is found)."""
    found: list[list[str]] = []
    want = f"--remote-debugging-port={port}"
    try:
        entries = [e for e in os.listdir(proc) if e.isdigit()]
    except OSError:
        return found
    uid = os.getuid()
    for pid in entries:
        base = os.path.join(proc, pid)
        try:
            if os.stat(base).st_uid != uid:
                continue
            with open(os.path.join(base, "cmdline"), "rb") as fh:
                # Chromium rewrites its process title: the whole command line may sit in ONE
                # NUL-terminated string, space separated. Only self-contained flags are
                # looked for, so splitting on both is exact enough.
                args = re.split(r"[\0\s]+", fh.read(65536).decode("utf-8", "replace"))
        except OSError:
            continue
        if want in args and not any(a.startswith("--type=") for a in args):
            found.append(args)
    return found

MOD_ALT, MOD_CTRL, MOD_META, MOD_SHIFT = 1, 2, 4, 8
_MODIFIERS = {
    "alt": MOD_ALT, "option": MOD_ALT,
    "control": MOD_CTRL, "ctrl": MOD_CTRL,
    "meta": MOD_META, "cmd": MOD_META, "command": MOD_META, "super": MOD_META, "win": MOD_META,
    "shift": MOD_SHIFT,
}
# name -> (key, code, windowsVirtualKeyCode, text)
_NAMED_KEYS: dict[str, tuple[str, str, int, str | None]] = {
    "enter": ("Enter", "Enter", 13, "\r"),
    "return": ("Enter", "Enter", 13, "\r"),
    "tab": ("Tab", "Tab", 9, None),
    "escape": ("Escape", "Escape", 27, None),
    "esc": ("Escape", "Escape", 27, None),
    "backspace": ("Backspace", "Backspace", 8, None),
    "delete": ("Delete", "Delete", 46, None),
    "del": ("Delete", "Delete", 46, None),
    "insert": ("Insert", "Insert", 45, None),
    "space": (" ", "Space", 32, " "),
    "arrowleft": ("ArrowLeft", "ArrowLeft", 37, None),
    "arrowup": ("ArrowUp", "ArrowUp", 38, None),
    "arrowright": ("ArrowRight", "ArrowRight", 39, None),
    "arrowdown": ("ArrowDown", "ArrowDown", 40, None),
    "left": ("ArrowLeft", "ArrowLeft", 37, None),
    "up": ("ArrowUp", "ArrowUp", 38, None),
    "right": ("ArrowRight", "ArrowRight", 39, None),
    "down": ("ArrowDown", "ArrowDown", 40, None),
    "home": ("Home", "Home", 36, None),
    "end": ("End", "End", 35, None),
    "pageup": ("PageUp", "PageUp", 33, None),
    "pagedown": ("PageDown", "PageDown", 34, None),
}
for _i in range(1, 13):
    _NAMED_KEYS[f"f{_i}"] = (f"F{_i}", f"F{_i}", 111 + _i, None)
# macOS Chrome only performs editing shortcuts sent through CDP when told the command.
_MAC_COMMANDS = {"a": "selectAll", "c": "copy", "v": "paste", "x": "cut", "z": "undo"}

_LOCAL_HOST_RE = re.compile(r"^(localhost|127\.\d+\.\d+\.\d+|\[::1\]|\d{1,3}(\.\d{1,3}){3})(:\d+)?(/|$)", re.I)
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")


def normalize_url(url: str) -> str:
    url = (url or "").strip()
    if not url:
        raise ToolError("url is required")
    low = url.lower()
    if low.startswith("javascript:"):
        raise ToolError("javascript: URLs are not allowed; use browser_eval to run JavaScript")
    if url.startswith("/"):
        return "file://" + url
    if url.startswith("~/"):
        return "file://" + os.path.expanduser(url)
    if _LOCAL_HOST_RE.match(url):
        return "http://" + url
    if low.startswith(("about:", "data:", "file:", "chrome:", "view-source:", "blob:")) or "://" in url:
        return url
    if _SCHEME_RE.match(url) and not re.match(r"^[^/:]+:\d+(/|$)", url):
        return url                       # e.g. mailto:
    return "https://" + url


def parse_key(spec: str) -> dict:
    """'Control+a' -> CDP Input.dispatchKeyEvent parameters (without 'type')."""
    raw = (spec or "").strip()
    if not raw:
        raise ToolError("key is required, e.g. Enter or Control+a")
    parts = ["+"] if raw == "+" else [p for p in raw.replace(" ", "").split("+")]
    if raw.endswith("++"):
        parts = [p for p in raw[:-2].split("+")] + ["+"]
    if any(p == "" for p in parts):
        raise ToolError(f"cannot parse key {spec!r}")
    mods = 0
    for name in parts[:-1]:
        bit = _MODIFIERS.get(name.lower())
        if bit is None:
            raise ToolError(f"unknown modifier {name!r} in {spec!r} (use Control, Shift, Alt, Meta)")
        mods |= bit
    last = parts[-1]
    named = _NAMED_KEYS.get(last.lower())
    if named:
        key, code, vk, text = named
    elif len(last) == 1:
        ch = last
        if mods & MOD_SHIFT and ch.isalpha():
            ch = ch.upper()
        key = ch
        if ch.isalpha():
            code, vk = f"Key{ch.upper()}", ord(ch.upper())
        elif ch.isdigit():
            code, vk = f"Digit{ch}", ord(ch)
        else:
            code, vk = "", 0
        text = ch
    else:
        raise ToolError(f"unknown key {last!r}. Examples: Enter, Escape, Tab, ArrowDown, PageDown, "
                        "Backspace, F5, a, Control+a, Shift+Tab")
    params: dict = {"modifiers": mods, "key": key, "code": code,
                    "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk}
    if text and not (mods & (MOD_CTRL | MOD_ALT | MOD_META)):
        params["text"] = text
        params["unmodifiedText"] = text
    if sys.platform == "darwin" and mods & (MOD_CTRL | MOD_META) and len(last) == 1:
        cmd = _MAC_COMMANDS.get(last.lower())
        if cmd:
            params["commands"] = [cmd]
    return params


@dataclass
class Tab:
    target_id: str
    seq: int
    url: str = ""
    title: str = ""
    opener: str | None = None
    session_id: str | None = None
    crashed: bool = False
    last_net: float = field(default_factory=time.monotonic)
    doc_status: int | None = None
    chooser: tuple[int | None, str] | None = None      # pending file chooser: (backendNodeId, mode)


class BrowserManager:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.conn: CDPConnection | None = None
        self.proc: asyncio.subprocess.Process | None = None
        self.tabs: dict[str, Tab] = {}
        self.current: str | None = None
        self.notes: list[str] = []
        self.sandbox = "unknown"                 # "on" | "off" | "unknown" — reported by /v1/health
        self.lock = asyncio.Lock()
        self._seq = 0
        self._ever_connected = False
        self._sessions: dict[str, str] = {}      # session id -> target id
        self._port_problem = ""
        self._sandbox_problem = ""
        self._launched_no_sandbox: bool | None = None
        self._listener_uids = listener_uids      # replaceable in tests

    @property
    def problem(self) -> str:
        """Why the browser cannot be used right now ('' when nothing is known to be wrong)."""
        return " ".join(p for p in (self._port_problem, self._sandbox_problem) if p)

    # =========================================================================================
    # connection / launch
    # =========================================================================================
    @property
    def http_base(self) -> str:
        return f"http://127.0.0.1:{self.cfg.cdp_port}"

    def _port_state(self) -> str:
        """Who listens on our CDP port: 'free', 'mine', or — raising PortSquatted — somebody
        else. The firewall only restricts who may *connect* to a program's CDP port; any account
        can *listen* on it while our browser is down, and whatever answers there would
        otherwise be taken for our browser (and see everything typed into it). So nothing is
        trusted on that port unless the listening socket belongs to this very uid."""
        port = self.cfg.cdp_port
        uids = self._listener_uids(port) if self._listener_uids else None
        if uids is None:
            if sys.platform.startswith("linux"):
                self._port_problem = (f"Cannot verify who owns the browser control port {port} "
                                      "(/proc/net/tcp is unreadable); refusing to use it.")
                raise PortSquatted(self._port_problem)
            self._port_problem = ""
            return "unverified"                   # development machine without /proc
        me = os.getuid()
        foreign = sorted({u for u in uids if u != me})
        if foreign:
            self._port_problem = (
                f"The browser control port 127.0.0.1:{port} is held by a process of another "
                f"account (uid {foreign[0]}), not by this program's browser. programd refuses to attach "
                "to it, and the program's browser cannot start until that process is gone. An "
                f"administrator must find and stop it: sudo ss -ltnp 'sport = :{port}'")
            log.error("CDP port %s is squatted by uid %s; refusing to attach", port, foreign[0])
            raise PortSquatted(self._port_problem)
        self._port_problem = ""
        return "mine" if uids else "free"

    async def _probe(self, timeout: float = 1.5) -> str | None:
        """Return the websocket URL of OUR browser if it answers on the CDP port. Raises
        PortSquatted when the port is in foreign hands."""
        if self._port_state() == "free":
            return None
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as http:
                async with http.get(self.http_base + "/json/version", allow_redirects=False) as resp:
                    if resp.status != 200:
                        return None
                    data = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
            return None
        ws = data.get("webSocketDebuggerUrl") if isinstance(data, dict) else None
        if not isinstance(ws, str) or not ws:
            return None
        # Never connect to the URL as given: only its path is used, on our own loopback port.
        try:
            path = urlsplit(ws).path
        except ValueError:
            path = ""
        if not _WS_PATH_RE.match(path):
            log.warning("ignoring unexpected webSocketDebuggerUrl from the CDP port: %.200r", ws)
            return None
        return f"ws://127.0.0.1:{self.cfg.cdp_port}{path}"

    async def status(self) -> str:
        if self.conn and self.conn.alive:
            return "up"
        try:
            return "up" if await self._probe(0.5) else "down"
        except PortSquatted:
            return "down"

    def sandbox_status(self) -> str:
        """'on' | 'off' | 'unknown' for /v1/health. A browser that is running is judged by its
        actual command line even before the first tool call connects to it (e.g. one that
        survived a programd restart); otherwise the last known state is reported."""
        cmdlines = own_browser_cmdlines(self.cfg.cdp_port)
        if cmdlines:
            self.sandbox = "off" if any("--no-sandbox" in args for args in cmdlines) else "on"
            self._sandbox_problem = ("The browser is running without its sandbox (--no-sandbox)."
                                     if self.sandbox == "off" else "")
        return self.sandbox

    def _extra_args(self, allowed: bool) -> list[str]:
        """CYBERTRON_BROWSER_ARGS, minus sandbox-disabling flags unless the operator opted in."""
        out = []
        for arg in self.cfg.browser_args:
            if not arg.startswith("--"):
                continue
            if arg.split("=", 1)[0] in _NO_SANDBOX_FLAGS and not allowed:
                log.warning("ignoring %s from CYBERTRON_BROWSER_ARGS: %s does not exist",
                            arg, self.cfg.allow_no_sandbox_file)
                continue
            out.append(arg)
        return out

    def _launch_args(self, binary: str, no_sandbox: bool = False, extra: list[str] | None = None) -> list[str]:
        w, h = self.cfg.screen_size
        args = [
            binary,
            f"--remote-debugging-port={self.cfg.cdp_port}",
            "--remote-debugging-address=127.0.0.1",
            f"--user-data-dir={self.cfg.chrome_profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--password-store=basic",
            "--use-mock-keychain",                    # macOS: HOME is the program home, which has no keychain
            "--disable-features=Translate,MediaRouter",
            "--hide-crash-restore-bubble",
            "--disable-session-crashed-bubble",
            "--noerrdialogs",
            "--start-maximized",
            "--window-position=0,0",
            f"--window-size={w},{h}",
        ]
        if not glob.glob("/dev/dri/renderD*"):
            args.append("--disable-gpu")              # VM desktop without a GPU
        if no_sandbox:
            args.append("--no-sandbox")
        if self.cfg.headless:
            args.append("--headless=new")
        args.extend(self._extra_args(False) if extra is None else extra)
        args.append("about:blank")
        return args

    def _chrome_log_tail(self, limit: int = 1500) -> str:
        try:
            data = (self.cfg.state_dir / "chrome.log").read_bytes()[-limit:]
            return data.decode("utf-8", "replace").strip()
        except OSError:
            return ""

    async def _spawn(self, binary: str, no_sandbox: bool = False,
                     extra: list[str] | None = None) -> asyncio.subprocess.Process:
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        self.cfg.chrome_profile.mkdir(parents=True, exist_ok=True)
        with open(self.cfg.state_dir / "chrome.log", "wb") as out:
            return await asyncio.create_subprocess_exec(
                *self._launch_args(binary, no_sandbox, extra),
                stdin=asyncio.subprocess.DEVNULL, stdout=out, stderr=asyncio.subprocess.STDOUT,
                cwd=str(self.cfg.home), env=self.cfg.child_env(with_secrets=False),
                start_new_session=True,
            )

    def _sandbox_refusal(self, tail: str) -> str:
        return ("The browser could not start: its security sandbox is not available on this "
                "machine, and Cybertron does not run a program's browser without one. This is for the "
                "machine's operator to fix, not the program: re-run Cybertron provisioning (it installs "
                "the AppArmor profile that lets the browser build its sandbox on Ubuntu 24.04) and "
                "restart the program's desktop. To accept the risk and run without a sandbox instead, "
                f"the operator can create the opt-in file: sudo touch {self.cfg.allow_no_sandbox_file}"
                f"\nBrowser log tail:\n{tail}")

    async def _launch(self) -> str:
        binary = self.cfg.find_browser()
        if not binary:
            raise ToolError("No browser is installed on this machine (looked for the path in "
                            "/etc/cybertron/browser, then google-chrome-stable, chromium, "
                            "chromium-browser).")
        if not self.cfg.display and not self.cfg.headless:
            raise ToolError("No X display is configured for this program; the browser cannot start.")
        # Always try with the sandbox first. --no-sandbox is used only after the sandbox has
        # demonstrably failed AND the operator opted in; it is never a silent fallback.
        allowed = self.cfg.no_sandbox_allowed()
        extra = self._extra_args(allowed)
        no_sandbox = any(a.split("=", 1)[0] == "--no-sandbox" for a in extra)
        for attempt in (1, 2):
            self._port_state()                       # raises PortSquatted: Chrome could not bind
            try:
                self.proc = await self._spawn(binary, no_sandbox, extra)
            except OSError as exc:
                raise ToolError(f"could not start the browser ({binary}): {exc}") from exc
            deadline = time.monotonic() + LAUNCH_WAIT_S
            exited: int | None = None
            try:
                while time.monotonic() < deadline:
                    ws = await self._probe(1.0)
                    if ws:
                        self._launched_no_sandbox = no_sandbox
                        return ws
                    if self.proc.returncode is not None:
                        exited = self.proc.returncode
                        # a launcher that handed over to a running instance may still bring the port up
                        for _ in range(10):
                            await asyncio.sleep(0.3)
                            ws = await self._probe(1.0)
                            if ws:
                                self._launched_no_sandbox = None    # not necessarily our process
                                return ws
                        break
                    await asyncio.sleep(0.25)
            except PortSquatted:
                # somebody else grabbed the port: the browser we started cannot be controlled
                with contextlib.suppress(ProcessLookupError):
                    self.proc.terminate()
                raise
            tail = self._chrome_log_tail()
            if exited is not None:
                if exited != 0 and not no_sandbox and _SANDBOX_FAIL_RE.search(tail):
                    if allowed and attempt == 1:
                        log.warning("browser sandbox could not start; %s exists, retrying with "
                                    "--no-sandbox", self.cfg.allow_no_sandbox_file)
                        no_sandbox = True
                        continue
                    self._sandbox_problem = ("The browser sandbox cannot start and running without "
                                             f"it is not allowed ({self.cfg.allow_no_sandbox_file} "
                                             "does not exist).")
                    log.error("browser sandbox could not start and %s does not exist; not "
                              "starting the browser", self.cfg.allow_no_sandbox_file)
                    raise ToolError(self._sandbox_refusal(tail))
                if exited == 0:
                    raise ToolError("The browser exited immediately: another browser window using "
                                    "the program's profile is probably already open without remote "
                                    "control. Close that browser window and try again.")
                raise ToolError(f"The browser exited at startup (code {exited}). Log tail:\n{tail}")
            with contextlib.suppress(ProcessLookupError):
                self.proc.terminate()
            raise ToolError(f"The browser did not open its control port within {LAUNCH_WAIT_S} s. "
                            f"Log tail:\n{tail}")
        raise ToolError("The browser could not be started.")

    def _detect_sandbox(self, launched: bool) -> str:
        """'on' / 'off' / 'unknown' for the browser we are now connected to. The process's
        real command line is authoritative (it also covers a browser somebody else started,
        e.g. from the desktop launcher); what we passed ourselves is the fallback."""
        cmdlines = own_browser_cmdlines(self.cfg.cdp_port)
        if cmdlines:
            return "off" if any("--no-sandbox" in args for args in cmdlines) else "on"
        if launched and self._launched_no_sandbox is not None:
            return "off" if self._launched_no_sandbox else "on"
        return "unknown"

    async def _drop_connection(self) -> None:
        if self.conn is not None:
            with contextlib.suppress(Exception):
                await self.conn.close()
        self.conn = None
        self.tabs.clear()
        self._sessions.clear()
        self.current = None

    async def ensure(self) -> None:
        """Make sure there is a live CDP connection, launching the browser if necessary."""
        if self.conn and self.conn.alive:
            return
        had_connection = self._ever_connected
        await self._drop_connection()
        ws = await self._probe()
        launched = False
        if not ws:
            ws = await self._launch()
            launched = True
        conn = CDPConnection(ws)
        try:
            await conn.connect()
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            raise ToolError(f"could not connect to the browser's control port: {exc}") from exc
        try:
            self._port_state()                   # again, now that the connection exists: narrows
        except PortSquatted:                     # the window between the check and the connect
            await conn.close()
            raise
        conn.on_event(self._on_event)
        self.conn = conn
        try:
            await conn.send("Target.setDiscoverTargets", {"discover": True})
            with contextlib.suppress(CDPError, CDPTimeout):
                downloads = self.cfg.home / "Downloads"
                downloads.mkdir(parents=True, exist_ok=True)
                await conn.send("Browser.setDownloadBehavior", {
                    "behavior": "allow", "downloadPath": str(downloads), "eventsEnabled": True})
        except (CDPClosed, CDPTimeout) as exc:
            await self._drop_connection()
            raise ToolError(f"the browser closed while connecting: {exc}") from exc
        self._ever_connected = True
        if launched and had_connection:
            self.notes.append("The browser was not running (closed or crashed) and has been "
                              "restarted; earlier tabs are gone.")
        self.sandbox = self._detect_sandbox(launched)
        if self.sandbox == "off":
            # never silent: journal, /v1/health, and the next tool result the model sees
            log.warning("browser is running with --no-sandbox")
            self._sandbox_problem = "The browser is running without its sandbox (--no-sandbox)."
            if SANDBOX_NOTE not in self.notes:
                self.notes.append(SANDBOX_NOTE)
        else:
            self._sandbox_problem = ""

    async def close(self) -> None:
        """Daemon shutdown: drop the connection; the browser window itself is left alone."""
        await self._drop_connection()

    # =========================================================================================
    # events
    # =========================================================================================
    def _on_event(self, method: str, params: dict, session_id: str | None):
        if method == "Target.targetCreated":
            self._track(params.get("targetInfo") or {})
        elif method == "Target.targetInfoChanged":
            info = params.get("targetInfo") or {}
            tab = self.tabs.get(info.get("targetId", ""))
            if tab:
                tab.url = info.get("url", tab.url)
                tab.title = info.get("title", tab.title)
            else:
                self._track(info)
        elif method == "Target.targetDestroyed":
            tid = params.get("targetId", "")
            tab = self.tabs.pop(tid, None)
            if tab and tab.session_id:
                self._sessions.pop(tab.session_id, None)
            if self.current == tid:
                self.current = None
        elif method == "Target.detachedFromTarget":
            sid = params.get("sessionId", "")
            tid = self._sessions.pop(sid, None)
            if tid and tid in self.tabs:
                self.tabs[tid].session_id = None
        elif method == "Target.targetCrashed" or method == "Inspector.targetCrashed":
            tid = params.get("targetId") or self._sessions.get(session_id or "", "")
            if tid in self.tabs:
                self.tabs[tid].crashed = True
        elif method == "Page.javascriptDialogOpening":
            return self._handle_dialog(params, session_id)
        elif method == "Page.fileChooserOpened":
            tab = self.tabs.get(self._sessions.get(session_id or "", ""))
            if tab:
                node = params.get("backendNodeId")
                tab.chooser = (node if isinstance(node, int) else None,
                               str(params.get("mode") or "selectSingle"))
                if CHOOSER_NOTE not in self.notes:
                    self.notes.append(CHOOSER_NOTE)
        elif method == "Page.frameNavigated":
            tab = self.tabs.get(self._sessions.get(session_id or "", ""))
            if tab and not (params.get("frame") or {}).get("parentId"):
                tab.chooser = None                    # the page that asked for a file is gone
        elif method.startswith("Network."):
            tab = self.tabs.get(self._sessions.get(session_id or "", ""))
            if tab:
                tab.last_net = time.monotonic()
                if (method == "Network.responseReceived" and params.get("type") == "Document"
                        and params.get("frameId") == tab.target_id):
                    tab.doc_status = (params.get("response") or {}).get("status")
        elif method == "Browser.downloadWillBegin":
            name = params.get("suggestedFilename") or params.get("url") or "file"
            self.notes.append(f"A download started: {name} (saved under ~/Downloads).")
        return None

    def _track(self, info: dict) -> None:
        if info.get("type") != "page":
            return
        tid = info.get("targetId")
        url = info.get("url", "")
        if not tid or tid in self.tabs or url.startswith(("devtools://", "chrome-extension://")):
            return
        self._seq += 1
        self.tabs[tid] = Tab(target_id=tid, seq=self._seq, url=url, title=info.get("title", ""),
                             opener=info.get("openerId"))

    async def _handle_dialog(self, params: dict, session_id: str | None) -> None:
        kind = params.get("type", "alert")
        message = (params.get("message") or "").strip()
        accept: dict = {"accept": True}
        if kind == "prompt":
            accept["promptText"] = params.get("defaultPrompt") or ""
        if kind == "beforeunload":
            note = "The page asked to confirm leaving; it was confirmed automatically."
        else:
            note = f"A JavaScript {kind} dialog appeared and was accepted automatically: \"{message[:300]}\""
        self.notes.append(note)
        if self.conn:
            with contextlib.suppress(CDPError, CDPClosed, CDPTimeout):
                await self.conn.send("Page.handleJavaScriptDialog", accept, session_id, timeout=5)

    # =========================================================================================
    # tabs / sessions
    # =========================================================================================
    def _ordered(self) -> list[Tab]:
        return sorted(self.tabs.values(), key=lambda t: t.seq)

    async def _send(self, tab: Tab, method: str, params: dict | None = None, timeout: float = 30.0) -> dict:
        assert self.conn is not None
        sid = await self._session(tab)
        return await self.conn.send(method, params, sid, timeout=timeout)

    async def _session(self, tab: Tab) -> str:
        assert self.conn is not None
        if tab.session_id:
            return tab.session_id
        try:
            res = await self.conn.send("Target.attachToTarget", {"targetId": tab.target_id, "flatten": True})
        except CDPError as exc:
            self.tabs.pop(tab.target_id, None)
            raise ToolError(f"the tab is gone: {exc.message}") from exc
        sid = res["sessionId"]
        tab.session_id = sid
        self._sessions[sid] = tab.target_id
        for method in ("Page.enable", "Runtime.enable", "Network.enable"):
            with contextlib.suppress(CDPError, CDPTimeout):
                await self.conn.send(method, None, sid, timeout=10)
        return sid

    async def _new_tab(self, url: str = "about:blank") -> Tab:
        assert self.conn is not None
        res = await self.conn.send("Target.createTarget", {"url": url})
        tid = res["targetId"]
        if tid not in self.tabs:
            self._track({"type": "page", "targetId": tid, "url": url})
        return self.tabs[tid]

    async def _current_tab(self) -> Tab:
        await self.ensure()
        tab = self.tabs.get(self.current or "")
        if tab is None:
            ordered = self._ordered()
            if not ordered:
                await asyncio.sleep(0.2)                 # discovery events may still be arriving
                ordered = self._ordered()
            tab = ordered[-1] if ordered else await self._new_tab()
            self.current = tab.target_id
        await self._session(tab)
        if tab.crashed:
            tab.crashed = False
            self.notes.append("The tab had crashed; it was reloaded.")
            with contextlib.suppress(CDPError, CDPTimeout):
                await self._send(tab, "Page.reload", timeout=10)
            await self._settle(tab, SETTLE_AFTER_ACTION_S)
        return tab

    def _tab_lines(self) -> list[str]:
        lines = []
        for i, tab in enumerate(self._ordered()):
            mark = "*" if tab.target_id == self.current else " "
            title = (tab.title or "(untitled)").replace("\n", " ")[:70]
            lines.append(f"{mark}[{i}] {title} — {tab.url[:110]}")
        return lines

    # =========================================================================================
    # page helpers
    # =========================================================================================
    async def _eval(self, tab: Tab, expression: str, by_value: bool = True, await_promise: bool = False,
                    timeout: float = EVAL_TIMEOUT_S, user_gesture: bool = False) -> dict:
        """Runtime.evaluate; returns the RemoteObject. Raises ToolError for page exceptions."""
        res = await self._send(tab, "Runtime.evaluate", {
            "expression": expression, "returnByValue": by_value, "awaitPromise": await_promise,
            "userGesture": user_gesture,
        }, timeout=timeout)
        if res.get("exceptionDetails"):
            raise ToolError("JavaScript error: " + _exception_text(res["exceptionDetails"]))
        return res.get("result") or {}

    async def _call(self, tab: Tab, object_id: str, function: str, args: list | None = None,
                    timeout: float = EVAL_TIMEOUT_S):
        res = await self._send(tab, "Runtime.callFunctionOn", {
            "objectId": object_id, "functionDeclaration": function,
            "arguments": [{"value": a} for a in (args or [])],
            "returnByValue": True, "awaitPromise": False, "userGesture": True,
        }, timeout=timeout)
        if res.get("exceptionDetails"):
            raise ToolError("JavaScript error: " + _exception_text(res["exceptionDetails"]))
        return (res.get("result") or {}).get("value")

    async def _ready_state(self, tab: Tab) -> str | None:
        try:
            obj = await self._eval(tab, "document.readyState", timeout=2)
            return obj.get("value")
        except (ToolError, CDPError, CDPTimeout):
            return None

    async def _settle(self, tab: Tab, max_wait: float) -> bool:
        """Wait until the document is complete and the network has been quiet for a moment."""
        start = time.monotonic()
        complete_at: float | None = None
        while True:
            now = time.monotonic()
            if now - start >= max_wait:
                return False
            if tab.target_id not in self.tabs:
                return True
            state = await self._ready_state(tab)
            now = time.monotonic()
            if state == "complete":
                complete_at = complete_at or now
                if now - tab.last_net >= NET_QUIET_S or now - complete_at >= QUIET_CAP_S:
                    return True
            else:
                complete_at = None
            await asyncio.sleep(0.1)

    async def _element(self, tab: Tab, ref) -> str:
        try:
            ref_num = int(ref)
        except (TypeError, ValueError):
            raise ToolError("ref must be the number of an element from the latest snapshot") from None
        obj = await self._eval(tab, page_js.FIND_JS.replace("__REF__", str(ref_num)), by_value=False)
        object_id = obj.get("objectId")
        if not object_id:
            raise ToolError(f"No element with ref {ref_num} on the current page. Refs change after "
                            "every navigation and snapshot — take a browser_snapshot and use a ref "
                            "from it.")
        return object_id

    async def _click_point(self, tab: Tab, object_id: str) -> tuple[float, float]:
        with contextlib.suppress(CDPError, CDPTimeout):
            await self._send(tab, "DOM.scrollIntoViewIfNeeded", {"objectId": object_id}, timeout=10)
        await asyncio.sleep(0.05)
        point: tuple[float, float] | None = None
        try:
            res = await self._send(tab, "DOM.getContentQuads", {"objectId": object_id}, timeout=10)
            for quad in res.get("quads") or []:
                xs, ys = quad[0::2], quad[1::2]
                if max(xs) - min(xs) >= 1 and max(ys) - min(ys) >= 1:
                    point = (sum(xs) / 4, sum(ys) / 4)
                    break
        except (CDPError, CDPTimeout):
            point = None
        if point is None:
            with contextlib.suppress(CDPError, CDPTimeout):
                res = await self._send(tab, "DOM.getBoxModel", {"objectId": object_id}, timeout=10)
                quad = (res.get("model") or {}).get("border") or []
                if len(quad) == 8:
                    point = (sum(quad[0::2]) / 4, sum(quad[1::2]) / 4)
        if point is None:
            rect = await self._call(tab, object_id, page_js.RECT_JS)
            if not rect or rect.get("w", 0) < 1 or rect.get("h", 0) < 1:
                raise ToolError("the element is not visible (it has no size); take a new snapshot")
            point = (rect["x"], rect["y"])
        return point

    async def _release(self, tab: Tab, method: str, params: dict) -> None:
        """Best effort when a call is cancelled between press and release: do not leave the
        button or key held down in the page."""
        with contextlib.suppress(Exception):
            await asyncio.shield(self._send(tab, method, params, timeout=3))

    async def _mouse_click(self, tab: Tab, x: float, y: float) -> None:
        base = {"x": x, "y": y, "button": "left", "clickCount": 1}
        release = {**base, "type": "mouseReleased", "buttons": 0}
        await self._send(tab, "Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, timeout=10)
        try:
            await self._send(tab, "Input.dispatchMouseEvent", {**base, "type": "mousePressed", "buttons": 1}, timeout=10)
            await self._send(tab, "Input.dispatchMouseEvent", release, timeout=10)
        except asyncio.CancelledError:
            await self._release(tab, "Input.dispatchMouseEvent", release)
            raise

    async def _key(self, tab: Tab, params: dict) -> None:
        down = dict(params)
        down["type"] = "keyDown" if params.get("text") else "rawKeyDown"
        up = {k: v for k, v in params.items() if k not in ("text", "unmodifiedText", "commands")}
        up["type"] = "keyUp"
        try:
            await self._send(tab, "Input.dispatchKeyEvent", down, timeout=10)
            await self._send(tab, "Input.dispatchKeyEvent", up, timeout=10)
        except asyncio.CancelledError:
            await self._release(tab, "Input.dispatchKeyEvent", up)
            raise

    @contextlib.asynccontextmanager
    async def _chooser_intercepted(self, tab: Tab):
        """While programd itself clicks or presses a key, file choosers are intercepted: instead
        of a native dialog that nothing in the snapshot shows (and that nobody closes), the
        page's request arrives as Page.fileChooserOpened and browser_type can answer it.
        Interception is switched off again afterwards so that a human using the same browser
        over VNC still gets the normal dialog."""
        tab.chooser = None                            # a new action dismisses an unanswered chooser
        with contextlib.suppress(CDPError, CDPTimeout):
            await self._send(tab, "Page.setInterceptFileChooserDialog", {"enabled": True}, timeout=5)
        try:
            yield
        finally:
            with contextlib.suppress(Exception):
                await asyncio.shield(self._send(tab, "Page.setInterceptFileChooserDialog",
                                                {"enabled": False}, timeout=5))

    @staticmethod
    def _upload_paths(text: str) -> list[str]:
        files = [os.path.expanduser(p.strip()) for p in text.split("\n") if p.strip()]
        missing = [p for p in files if not os.path.isfile(p)]
        if not files or missing:
            raise ToolError("To upload, text must be the path of an existing file (one path per "
                            f"line for several){': not found: ' + ', '.join(missing) if missing else ''}.")
        return files

    async def _after_action(self, tab: Tab, seq_before: int) -> tuple[Tab, list[str]]:
        """After a click/keypress: follow a newly opened tab, wait for the page to settle."""
        notes: list[str] = []
        await asyncio.sleep(0.25)
        await self.ensure()                               # raises if the browser died
        newer = [t for t in self._ordered() if t.seq > seq_before]
        if newer:
            tab = newer[-1]
            self.current = tab.target_id
            with contextlib.suppress(CDPError, CDPTimeout):
                await self._send(tab, "Page.bringToFront", timeout=5)
            notes.append("The action opened a new tab; switched to it.")
        elif tab.target_id not in self.tabs:
            tab = await self._current_tab()
            notes.append("The tab was closed by the action; switched to another tab.")
        if not await self._settle(tab, SETTLE_AFTER_ACTION_S):
            notes.append("(the page was still loading when this snapshot was taken)")
        return tab, notes

    # =========================================================================================
    # snapshot
    # =========================================================================================
    async def _snapshot(self, tab: Tab, lead: list[str] | None = None) -> ToolResult:
        js = (page_js.SNAPSHOT_JS.replace("__MAX_EL__", str(MAX_ELEMENTS))
              .replace("__MAX_TEXT__", str(MAX_TEXT)))
        data = None
        last_error = ""
        for _attempt in range(4):
            try:
                obj = await self._eval(tab, js)
                data = obj.get("value")
                if isinstance(data, dict):
                    break
                last_error = "the page returned no data"
            except (ToolError, CDPError, CDPTimeout) as exc:   # page navigating: context destroyed
                last_error = str(exc)
            await asyncio.sleep(0.4)
            if tab.target_id not in self.tabs:
                tab = await self._current_tab()
        if not isinstance(data, dict):
            raise ToolError(f"could not read the page: {last_error}")

        tab.url = data.get("url") or tab.url
        tab.title = data.get("title") or tab.title
        out: list[str] = []
        pending, self.notes = self.notes, []
        for note in (lead or []) + pending:
            out.append(note if note.startswith("(") else f"Note: {note}")
        out.append(f"URL: {data.get('url', '')}")
        out.append(f"Title: {data.get('title', '') or '(none)'}")
        if tab.doc_status and tab.doc_status >= 400:
            out.append(f"HTTP status: {tab.doc_status}")
        tabs = self._tab_lines()
        if len(tabs) > 1:
            out.append("Tabs (* = current):")
            out.extend("  " + line for line in tabs)
        scroll = data.get("scroll") or {}
        if scroll.get("max", 0) > 0:
            out.append(f"Scroll: {scroll.get('y', 0)} of {scroll.get('max', 0)} px "
                       f"(viewport {scroll.get('vw')}x{scroll.get('vh')})")
        elements = data.get("elements") or []
        if elements:
            out.append("")
            out.append("Interactive elements ([ref] role \"name\"):")
            out.extend(_format_element(e) for e in elements)
            if data.get("omitted"):
                out.append(f"(+{data['omitted']} more elements not listed — scroll or use browser_eval)")
        else:
            out.append("")
            out.append("Interactive elements: none found")
        for src in data.get("crossFrames") or []:
            out.append(f"(embedded cross-origin frame not inspected: {src})")
        text = data.get("text") or ""
        out.append("")
        # keep the whole snapshot under the wire cap so elements are never cut in the middle
        room = max(1500, SNAPSHOT_BUDGET - sum(len(line) + 1 for line in out))
        if len(text) > room:
            text = text[:room]
            data["truncated"] = True
        if text:
            head = "Page text"
            if data.get("skippedAbove"):
                head += " (from the current scroll position)"
            out.append(head + ":")
            out.append(text)
            if data.get("truncated"):
                out.append(f"[page text cut at {len(text)} of about {data.get('fullTextLength', '?')} "
                           "characters — browser_scroll down to read on]")
        else:
            out.append("Page text: (empty)")
        return ToolResult(ok=True, text="\n".join(out),
                          meta={"url": data.get("url", ""), "title": data.get("title", ""),
                                "elements": len(elements)})

    # =========================================================================================
    # tools
    # =========================================================================================
    async def run(self, name: str, args: dict) -> ToolResult:
        """Entry point for every browser_* tool. Serialised; survives a vanished browser."""
        handler = getattr(self, "_tool_" + name.removeprefix("browser_"), None)
        if handler is None:
            raise ToolError(f"unknown browser tool {name}")
        async with self.lock:
            for attempt in (1, 2):
                try:
                    res = await handler(args)
                    if self.sandbox != "unknown":
                        res.meta.setdefault("browser_sandbox", self.sandbox)
                    return res
                except CDPClosed:
                    await self._drop_connection()
                    if attempt == 1 and name in ("browser_navigate", "browser_snapshot", "browser_tabs"):
                        continue
                    raise ToolError("The browser closed during this action. It will be restarted "
                                    "on the next browser tool call.") from None
                except CDPTimeout as exc:
                    raise ToolError(f"The browser did not respond in time ({exc}). The page may be "
                                    "busy or showing a dialog; try browser_snapshot, or "
                                    "desktop_screenshot to look at the screen.") from None
                except CDPError as exc:
                    raise ToolError(f"Browser error: {exc}") from None
        raise ToolError("browser action failed")

    async def _tool_navigate(self, args: dict) -> ToolResult:
        url = normalize_url(str(args.get("url") or ""))
        tab = await self._current_tab()
        assert self.conn is not None
        sid = await self._session(tab)
        tab.doc_status = None
        loaded = self.conn.wait_event(lambda m, p, s: m == "Page.loadEventFired" and s == sid)
        notes: list[str] = []
        try:
            try:
                res = await self._send(tab, "Page.navigate", {"url": url}, timeout=30)
            except CDPTimeout:
                res = {"loaderId": "pending"}
            error = res.get("errorText")
            if error and error != "net::ERR_ABORTED":
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(asyncio.shield(loaded), 3)
                hint = ""
                if "NAME_NOT_RESOLVED" in error or "INTERNET_DISCONNECTED" in error or "ADDRESS_UNREACHABLE" in error:
                    hint = " (check the address; this program may also have no internet access)"
                raise ToolError(f"Could not load {url}: {error}{hint}")
            if error == "net::ERR_ABORTED":
                notes.append("(the navigation was aborted — the URL probably started a download)")
            elif res.get("loaderId"):
                try:
                    await asyncio.wait_for(asyncio.shield(loaded), LOAD_TIMEOUT_S)
                except asyncio.TimeoutError:
                    notes.append(f"(the page was still loading after {LOAD_TIMEOUT_S} s; this is its current state)")
        finally:
            if not loaded.done():
                loaded.cancel()
            else:
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    loaded.exception()
        await self._settle(tab, 4)
        with contextlib.suppress(CDPError, CDPTimeout):
            await self._send(tab, "Page.bringToFront", timeout=5)
        return await self._snapshot(tab, notes)

    async def _tool_snapshot(self, args: dict) -> ToolResult:
        tab = await self._current_tab()
        return await self._snapshot(tab)

    async def _tool_click(self, args: dict) -> ToolResult:
        if args.get("ref") is None:
            raise ToolError("ref is required")
        tab = await self._current_tab()
        object_id = await self._element(tab, args.get("ref"))
        x, y = await self._click_point(tab, object_id)
        notes: list[str] = []
        with contextlib.suppress(ToolError, CDPError, CDPTimeout):
            hit = await self._call(tab, object_id, page_js.HIT_JS, [x, y], timeout=5)
            if isinstance(hit, dict) and not hit.get("ok"):
                notes.append(f"(another element covers the centre of [{args.get('ref')}] — the click "
                             f"landed on: {hit.get('hit')})")
        seq = self._seq
        async with self._chooser_intercepted(tab):
            await self._mouse_click(tab, x, y)
            tab, more = await self._after_action(tab, seq)
        return await self._snapshot(tab, [f"(clicked [{args.get('ref')}])"] + notes + more)

    async def _tool_type(self, args: dict) -> ToolResult:
        if args.get("ref") is None:
            raise ToolError("ref is required")
        text = args.get("text")
        if not isinstance(text, str):
            raise ToolError("text must be a string")
        tab = await self._current_tab()
        object_id = await self._element(tab, args.get("ref"))
        with contextlib.suppress(CDPError, CDPTimeout):
            await self._send(tab, "DOM.scrollIntoViewIfNeeded", {"objectId": object_id}, timeout=10)
        info = await self._call(tab, object_id, page_js.FOCUS_JS)
        if not isinstance(info, dict):
            raise ToolError("could not focus the element; take a new snapshot")
        notes: list[str] = []
        kind = info.get("kind")
        seq = self._seq
        chooser = tab.chooser
        if chooser and kind != "file" and (info.get("error") or info.get("warn")):
            # The element is not something one types into (the upload button that was just
            # clicked): the text answers the file chooser the page opened.
            node, mode = chooser
            try:
                files = self._upload_paths(text)
            except ToolError as exc:
                raise ToolError(f"The page is waiting for a file (it opened a file chooser). {exc} "
                                "To dismiss the chooser instead, click something else.") from None
            if mode != "selectMultiple" and len(files) > 1:
                raise ToolError("This file chooser accepts a single file; give one path.")
            if node is None:
                raise ToolError("The browser did not say which input the file chooser belongs "
                                "to; use browser_type on the file-input element itself.")
            await self._send(tab, "DOM.setFileInputFiles", {"files": files, "backendNodeId": node}, timeout=15)
            tab.chooser = None
            notes.append(f"(attached {len(files)} file(s) to the file chooser the page opened)")
            tab, more = await self._after_action(tab, seq)
            return await self._snapshot(tab, notes + more)
        if info.get("error"):
            raise ToolError(f"Cannot type into [{args.get('ref')}]: {info['error']}.")
        if kind == "select":
            res = await self._call(tab, object_id, page_js.SELECT_JS, [text]) or {}
            if res.get("error"):
                opts = " | ".join(res.get("options") or [])
                raise ToolError(f"Cannot select {text!r}: {res['error']}. Options: {opts}")
            notes.append(f"(selected \"{res.get('selected')}\" in [{args.get('ref')}])")
        elif kind == "file":
            files = self._upload_paths(text)
            if not info.get("multiple") and len(files) > 1:
                raise ToolError("This file input accepts a single file; give one path.")
            await self._send(tab, "DOM.setFileInputFiles", {"files": files, "objectId": object_id}, timeout=15)
            tab.chooser = None
            notes.append(f"(attached {len(files)} file(s) to [{args.get('ref')}])")
        elif kind == "set":
            res = await self._call(tab, object_id, page_js.SET_VALUE_JS, [text]) or {}
            if res.get("value") != text:
                notes.append(f"(the {info.get('type')} field did not accept {text!r}; its value is "
                             f"now {res.get('value')!r} — use the field's native format, e.g. "
                             "2025-01-31 for a date)")
            else:
                notes.append(f"(set [{args.get('ref')}] to {text!r})")
        else:
            if text:
                await self._send(tab, "Input.insertText", {"text": text}, timeout=15)
            elif info.get("had"):
                await self._key(tab, parse_key("Backspace"))
            if info.get("warn"):
                notes.append(f"({info['warn']})")
            notes.append(f"(typed {len(text)} characters into [{args.get('ref')}])")
        if args.get("submit"):
            async with self._chooser_intercepted(tab):
                await self._key(tab, parse_key("Enter"))
                notes.append("(pressed Enter)")
                tab, more = await self._after_action(tab, seq)
        else:
            tab, more = await self._after_action(tab, seq)
        return await self._snapshot(tab, notes + more)

    async def _tool_press(self, args: dict) -> ToolResult:
        params = parse_key(str(args.get("key") or ""))
        tab = await self._current_tab()
        seq = self._seq
        async with self._chooser_intercepted(tab):     # Enter/Space on an upload control
            await self._key(tab, params)
            tab, more = await self._after_action(tab, seq)
        return await self._snapshot(tab, [f"(pressed {args.get('key')})"] + more)

    async def _tool_scroll(self, args: dict) -> ToolResult:
        direction = (args.get("direction") or "down").lower()
        if direction not in ("down", "up"):
            raise ToolError("direction must be 'down' or 'up'")
        tab = await self._current_tab()
        dims = (await self._eval(tab, "({y: window.scrollY, vh: window.innerHeight, vw: window.innerWidth})")).get("value") or {}
        vh, vw = dims.get("vh") or 800, dims.get("vw") or 1200
        amount = args.get("amount")
        try:
            amount = int(amount) if amount else int(vh * 0.8)
        except (TypeError, ValueError):
            raise ToolError("amount must be a number of pixels") from None
        amount = max(1, min(amount, 20000))
        delta = amount if direction == "down" else -amount
        before = dims.get("y", 0)
        await self._send(tab, "Input.dispatchMouseEvent", {
            "type": "mouseWheel", "x": vw / 2, "y": vh / 2, "deltaX": 0, "deltaY": delta}, timeout=10)
        await asyncio.sleep(0.35)
        after = (await self._eval(tab, "window.scrollY")).get("value")
        notes = []
        if after == before:
            # wheel did not move the document (pointer over a fixed layer?) — scroll it directly
            await self._eval(tab, f"(document.scrollingElement || document.documentElement).scrollBy(0, {delta})")
            await asyncio.sleep(0.2)
            after = (await self._eval(tab, "window.scrollY")).get("value")
            if after == before:
                edge = "bottom" if direction == "down" else "top"
                notes.append(f"(the page did not scroll — it is probably already at the {edge}, or the "
                             "content scrolls inside an inner panel)")
        await self._settle(tab, 2)
        return await self._snapshot(tab, [f"(scrolled {direction} {amount} px)"] + notes)

    async def _tool_back(self, args: dict) -> ToolResult:
        tab = await self._current_tab()
        hist = await self._send(tab, "Page.getNavigationHistory", timeout=10)
        index = hist.get("currentIndex", 0)
        entries = hist.get("entries") or []
        if index <= 0 or not entries:
            raise ToolError("There is no previous page in this tab's history.")
        await self._send(tab, "Page.navigateToHistoryEntry", {"entryId": entries[index - 1]["id"]}, timeout=15)
        await asyncio.sleep(0.2)
        notes = ["(went back)"]
        if not await self._settle(tab, SETTLE_AFTER_ACTION_S):
            notes.append("(the page was still loading when this snapshot was taken)")
        return await self._snapshot(tab, notes)

    async def _tool_tabs(self, args: dict) -> ToolResult:
        action = (args.get("action") or "list").lower()
        if action not in ("list", "new", "select", "close"):
            raise ToolError("action must be list, new, select or close")
        current = await self._current_tab()
        assert self.conn is not None

        def pick(default_current: bool) -> Tab:
            index = args.get("index")
            ordered = self._ordered()
            if index is None or index == "":
                if default_current:
                    return current
                raise ToolError("index is required for select (see the tab list)")
            try:
                i = int(index)
            except (TypeError, ValueError):
                raise ToolError("index must be a number from the tab list") from None
            if not 0 <= i < len(ordered):
                raise ToolError(f"no tab with index {i}; there are {len(ordered)} tabs (0-{len(ordered) - 1})")
            return ordered[i]

        if action == "list":
            return ToolResult(ok=True, text="Tabs (* = current):\n" + "\n".join(self._tab_lines()),
                              meta={"count": len(self.tabs)})
        if action == "new":
            url = normalize_url(str(args["url"])) if args.get("url") else "about:blank"
            tab = await self._new_tab(url)
            self.current = tab.target_id
            await self._session(tab)
            await asyncio.sleep(0.2)
            await self._settle(tab, LOAD_TIMEOUT_S if url != "about:blank" else 3)
            return await self._snapshot(tab, ["(opened a new tab)"])
        if action == "select":
            tab = pick(default_current=False)
            self.current = tab.target_id
            with contextlib.suppress(CDPError, CDPTimeout):
                await self.conn.send("Target.activateTarget", {"targetId": tab.target_id}, timeout=5)
            await self._session(tab)
            with contextlib.suppress(CDPError, CDPTimeout):
                await self._send(tab, "Page.bringToFront", timeout=5)
            return await self._snapshot(tab, ["(switched tab)"])
        # close
        tab = pick(default_current=True)
        if len(self.tabs) <= 1:
            await self._new_tab()                        # closing the last tab would quit the browser
        with contextlib.suppress(CDPError):
            await self.conn.send("Target.closeTarget", {"targetId": tab.target_id}, timeout=10)
        for _ in range(20):
            if tab.target_id not in self.tabs:
                break
            await asyncio.sleep(0.05)
        self.tabs.pop(tab.target_id, None)
        if self.current == tab.target_id:
            self.current = None
        now = await self._current_tab()
        with contextlib.suppress(CDPError, CDPTimeout):
            await self._send(now, "Page.bringToFront", timeout=5)
        return ToolResult(ok=True, text="Closed the tab.\nTabs (* = current):\n" + "\n".join(self._tab_lines()),
                          meta={"count": len(self.tabs)})

    async def _tool_eval(self, args: dict) -> ToolResult:
        js = args.get("js")
        if not isinstance(js, str) or not js.strip():
            raise ToolError("js must be a non-empty string")
        tab = await self._current_tab()

        async def run(expression: str, repl: bool = False) -> dict:
            return await self._send(tab, "Runtime.evaluate", {
                "expression": expression, "returnByValue": True, "awaitPromise": True,
                "userGesture": True, "replMode": repl,
            }, timeout=30)

        # Syntax errors are raised before anything runs, so retrying in another form is safe.
        res = await run(js)
        details = res.get("exceptionDetails")
        if details and "SyntaxError" in _exception_text(details):
            message = _exception_text(details)
            if "Illegal return" in message:
                attempts = [(f"(async () => {{\n{js}\n}})()", False)]
            elif "await is only valid" in message:
                attempts = [(f"(async () => (\n{js}\n))()", False), (f"(async () => {{\n{js}\n}})()", False)]
            elif "has already been declared" in message:
                attempts = [(js, True)]              # const/let left over from an earlier call
            else:
                attempts = []
            for expression, repl in attempts:
                retry = await run(expression, repl)
                retry_details = retry.get("exceptionDetails")
                if not (retry_details and "SyntaxError" in _exception_text(retry_details)):
                    res, details = retry, retry_details
                    break
        if details:
            raise ToolError("JavaScript error: " + _exception_text(details))
        obj = res.get("result") or {}
        if "value" in obj:
            try:
                text = json.dumps(obj["value"], ensure_ascii=False, indent=2)
            except (TypeError, ValueError):
                text = str(obj["value"])
        elif obj.get("type") == "undefined":
            text = "undefined"
        elif obj.get("unserializableValue"):
            text = str(obj["unserializableValue"])
        else:
            text = obj.get("description") or obj.get("type") or "undefined"
        pending, self.notes = self.notes, []
        prefix = "".join(f"Note: {n}\n" for n in pending)
        return ToolResult(ok=True, text=prefix + text)

    async def _tool_wait(self, args: dict) -> ToolResult:
        text = args.get("text")
        seconds = args.get("seconds")
        try:
            seconds = float(seconds) if seconds not in (None, "") else None
        except (TypeError, ValueError):
            raise ToolError("seconds must be a number") from None
        tab = await self._current_tab()
        if text:
            limit = max(0.5, min(seconds if seconds is not None else 10.0, BROWSER_WAIT_MAX))
            expr = page_js.HAS_TEXT_JS.replace("__TEXT__", json.dumps(str(text)))
            start = time.monotonic()
            found = False
            while True:
                try:
                    found = bool((await self._eval(tab, expr, timeout=5)).get("value"))
                except (ToolError, CDPError, CDPTimeout):
                    found = False                         # page navigating
                if found or time.monotonic() - start >= limit:
                    break
                await asyncio.sleep(0.25)
                if tab.target_id not in self.tabs:
                    tab = await self._current_tab()
            waited = time.monotonic() - start
            lead = (f"(the text {str(text)!r} appeared after {waited:.1f} s)" if found
                    else f"(the text {str(text)!r} did NOT appear within {limit:g} s)")
            res = await self._snapshot(tab, [lead])
            res.meta["found"] = found
            return res
        wait = max(0.0, min(seconds if seconds is not None else 1.0, BROWSER_WAIT_MAX))
        await asyncio.sleep(wait)
        if tab.target_id not in self.tabs:
            tab = await self._current_tab()
        return await self._snapshot(tab, [f"(waited {wait:g} s)"])


def _exception_text(details: dict) -> str:
    exc = details.get("exception") or {}
    text = exc.get("description") or exc.get("value") or details.get("text") or "unknown error"
    return str(text)[:1500]


def _format_element(e: dict) -> str:
    line = f"[{e.get('ref')}] {e.get('role', 'element')}"
    if e.get("type"):
        line += f"({e['type']})"
    line += f" \"{e.get('name', '')}\""
    if "value" in e and e.get("value") not in (None, ""):
        line += f" value=\"{e['value']}\""
    elif e.get("role") in ("textbox", "searchbox", "combobox") and "value" in e:
        line += " value=\"\""
    if e.get("options"):
        line += " options: " + " | ".join(e["options"])
    if e.get("href"):
        line += f" -> {e['href']}"
    if len(line) > ELEMENT_LINE_MAX:
        line = line[:ELEMENT_LINE_MAX - 1] + "\u2026"
    if e.get("states"):
        line += " (" + ", ".join(e["states"]) + ")"
    return line
