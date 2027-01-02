"""Runtime configuration of one programd instance."""

from __future__ import annotations

import os
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from cybertron_common import paths


_SERVICE_ONLY_ENV = (
    "PYTHONPATH", "PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE",
    "INVOCATION_ID", "JOURNAL_STREAM", "SYSTEMD_EXEC_PID", "NOTIFY_SOCKET", "WATCHDOG_USEC",
    "WATCHDOG_PID", "MEMORY_PRESSURE_WATCH", "MEMORY_PRESSURE_WRITE",
)
# Never removed from the inherited environment even if a resource file names them (the server
# and gridctl reject these names, so this only matters for a hand-edited file).
_PROTECTED_ENV = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "DISPLAY", "XAUTHORITY", "LANG",
    "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR",
})


@dataclass
class Config:
    slug: str
    home: Path
    socket_path: Path
    display: str              # ":10" (may be "" on a dev machine without X)
    cdp_port: int
    geometry: str
    env_file: Path
    browser_file: Path = paths.BROWSER_FILE
    browser_override: str = ""      # CYBERTRON_BROWSER (dev/tests)
    headless: bool = False          # CYBERTRON_BROWSER_HEADLESS=1 (dev/tests)
    browser_args: list[str] = field(default_factory=list)   # CYBERTRON_BROWSER_ARGS (extra flags)
    allow_no_sandbox_file: Path = paths.ALLOW_NO_SANDBOX_FILE
    # resource variable names found in the inherited environment at start-up (see load_config)
    inherited_secret_keys: frozenset = frozenset()
    run_env_file: Path | None = None        # read instead of env_file as soon as it exists

    # ---- derived paths ----------------------------------------------------------------------
    @property
    def state_dir(self) -> Path:
        return paths.state_dir(self.home)

    @property
    def terminal_log(self) -> Path:
        return paths.terminal_log(self.home)

    @property
    def chrome_profile(self) -> Path:
        return paths.chrome_profile(self.home)

    @property
    def inbox_dir(self) -> Path:
        return paths.inbox_dir(self.home)

    @property
    def jobs_dir(self) -> Path:
        return paths.jobs_dir(self.home)

    @property
    def screen_size(self) -> tuple[int, int]:
        try:
            w, h = self.geometry.lower().split("x", 1)
            return max(320, int(w)), max(240, int(h))
        except (ValueError, AttributeError):
            return 1440, 900

    def ensure_dirs(self) -> None:
        for d in (self.state_dir, self.inbox_dir, self.jobs_dir):
            d.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.state_dir, 0o700)
        except OSError:
            pass

    # ---- environment for child processes ------------------------------------------------------
    def program_env_vars(self) -> dict[str, str]:
        """KEY=value pairs from /run/cybertron-env/<slug>.env, or from /etc/cybertron/programs/<slug>.env
        as long as an upgraded grid has not written the first one (re-read on every call so the
        user's resource changes apply without a restart). Values are taken verbatim: this
        file is the only source of resource variables and this is its only parser."""
        if self.run_env_file is not None and self.run_env_file.exists():
            return paths.parse_env_file_raw(self.run_env_file)
        return paths.parse_env_file_raw(self.env_file)

    def child_env(self, with_secrets: bool = True) -> dict[str, str]:
        env = dict(os.environ)
        # Service plumbing of programd itself (set by programd-run.sh / systemd) must not leak into
        # the program's shell, browser and apps: PYTHONPATH would put Cybertron's own packages on
        # the import path of every Python script the program runs.
        for key in _SERVICE_ONLY_ENV:
            env.pop(key, None)
        # Resource variables may also sit in programd's own environment (a unit that still loads
        # the .env through EnvironmentFile=, where systemd re-quotes the values). Those copies
        # are never passed on: secrets come from the file, verbatim, or not at all.
        secrets_now = self.program_env_vars()
        for key in (*self.inherited_secret_keys, *secrets_now):
            if key not in _PROTECTED_ENV:
                env.pop(key, None)
        if with_secrets:
            env.update(secrets_now)
        env["HOME"] = str(self.home)
        if self.display:
            env["DISPLAY"] = self.display
        env.setdefault("LANG", "C.UTF-8")
        return env

    # ---- browser sandbox opt-out ---------------------------------------------------------------
    def no_sandbox_allowed(self) -> bool:
        """True only when the operator created /etc/cybertron/allow-no-sandbox. The directory
        is root-owned on a provisioned machine, so a program cannot create the file; a file owned
        by this very (non-root) account in the real /etc/cybertron is ignored all the same."""
        try:
            st = os.stat(self.allow_no_sandbox_file)
        except OSError:
            return False
        uid = os.getuid() if hasattr(os, "getuid") else 0
        if (uid != 0 and st.st_uid == uid and not os.environ.get("CYBERTRON_ETC")
                and self.allow_no_sandbox_file == paths.ALLOW_NO_SANDBOX_FILE):
            return False
        return True

    # ---- browser binary ---------------------------------------------------------------------
    def find_browser(self) -> str | None:
        candidates: list[str] = []
        if self.browser_override:
            candidates.append(self.browser_override)
        try:
            line = self.browser_file.read_text(encoding="utf-8").strip().splitlines()
            if line and line[0].strip():
                candidates.append(line[0].strip())
        except OSError:
            pass
        candidates.extend(paths.BROWSER_FALLBACKS)
        for cand in candidates:
            if os.path.isabs(cand):
                if os.access(cand, os.X_OK):
                    return cand
            else:
                found = shutil.which(cand)
                if found:
                    return found
        return None


def load_config(slug: str, home: str | None = None, socket_path: str | None = None) -> Config:
    """Build the Config from the process environment (systemd EnvironmentFile) with the program's
    .conf file as fallback."""
    if not paths.valid_slug(slug):
        raise ValueError(f"invalid slug: {slug!r}")
    conf = paths.parse_kv_file(paths.program_conf(slug))

    def setting(key: str, default: str = "") -> str:
        return os.environ.get(key) or conf.get(key) or default

    display = os.environ.get("DISPLAY", "")
    display_num = setting("DISPLAY_NUM")
    if display_num.isdigit():
        display = f":{int(display_num)}"
    cdp = setting("CDP_PORT")
    if cdp.isdigit():
        cdp_port = int(cdp)
    elif display_num.isdigit():
        cdp_port = paths.cdp_port(int(display_num))
    else:
        cdp_port = paths.CDP_PORT_BASE
    home_path = Path(home or os.environ.get("CYBERTRON_PROGRAM_HOME") or Path.home())
    chosen = os.environ.get("CYBERTRON_PROGRAM_ENV_FILE")
    env_file = Path(chosen or paths.program_env(slug))
    run_env_file = None if chosen else paths.program_env_run(slug)
    # Drop resource variables that the service manager put into programd's own environment: the
    # file is re-read verbatim for every child, and nothing in programd reads them from os.environ.
    inherited = frozenset(k for k in {**paths.parse_env_file_raw(env_file),
                                      **(paths.parse_env_file_raw(run_env_file) if run_env_file else {})}
                          if k in os.environ and k not in _PROTECTED_ENV)
    for key in inherited:
        os.environ.pop(key, None)
    return Config(
        slug=slug,
        home=home_path,
        socket_path=Path(socket_path or os.environ.get("CYBERTRON_PROGRAMD_SOCKET") or paths.programd_socket(slug)),
        display=display,
        cdp_port=cdp_port,
        geometry=setting("GEOMETRY", paths.DEFAULT_GEOMETRY),
        env_file=env_file,
        inherited_secret_keys=inherited,
        run_env_file=run_env_file,
        browser_override=os.environ.get("CYBERTRON_BROWSER", ""),
        headless=os.environ.get("CYBERTRON_BROWSER_HEADLESS", "") in ("1", "true", "yes"),
        browser_args=shlex.split(os.environ.get("CYBERTRON_BROWSER_ARGS", "")),
    )
