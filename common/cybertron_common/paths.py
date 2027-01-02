"""Machine layout constants (SPEC section 1).

Everything here is a plain value or a tiny pure helper so that the server, programd and tests can
all import it without side effects. Environment overrides exist only for development/tests:

  CYBERTRON_ETC     replaces /etc/cybertron
  CYBERTRON_RUN     replaces /run/cybertron
  CYBERTRON_DATA    replaces /var/lib/cybertron
  CYBERTRON_ROOT    replaces /opt/cybertron
  CYBERTRON_UPDATE  replaces /var/lib/cybertron-update
  CYBERTRON_SECRETS replaces /run/cybertron-secrets
"""

from __future__ import annotations

import os
import re
from pathlib import Path

# --- identities -----------------------------------------------------------------------------
SERVICE_USER = "cybertron"
SERVICE_GROUP = "cybertron"
PROGRAMS_GROUP = "cybertron-programs"
PROGRAM_USER_PREFIX = "program-"

SLUG_PATTERN = r"^[a-z][a-z0-9-]{0,23}$"
SLUG_RE = re.compile(SLUG_PATTERN)

# --- directories ----------------------------------------------------------------------------
INSTALL_DIR = Path(os.environ.get("CYBERTRON_ROOT", "/opt/cybertron"))
ETC_DIR = Path(os.environ.get("CYBERTRON_ETC", "/etc/cybertron"))
RUN_DIR = Path(os.environ.get("CYBERTRON_RUN", "/run/cybertron"))
DATA_DIR = Path(os.environ.get("CYBERTRON_DATA", "/var/lib/cybertron"))
# The keys that open the stored secrets, while the machine runs (memory, 0750 root:cybertron; SPEC section 4.7).
SECRETS_RUN_DIR = Path(os.environ.get("CYBERTRON_SECRETS", "/run/cybertron-secrets"))

WEB_DIR = INSTALL_DIR / "web"
NOVNC_DIR = Path("/usr/share/novnc")
GRIDCTL = INSTALL_DIR / "vm" / "gridctl"
VERSION_FILE = INSTALL_DIR / "VERSION.json"   # what is installed; written by provision.sh (SPEC section 9)

# The updater, vm/cybertron-update (SPEC section 12). Both folders belong to root.
UPDATE_DIR = Path(os.environ.get("CYBERTRON_UPDATE", "/var/lib/cybertron-update"))
UPDATE_STATUS_FILE = UPDATE_DIR / "status.json"     # how an upgrade is going; the one file in it that others may read
RELEASE_SIGNERS_FILE = Path("/usr/local/lib/cybertron-update/current/release-signers")  # the keys in force

ENV_FILE = ETC_DIR / "cybertron.env"
SETUP_TOKEN_FILE = ETC_DIR / "setup-token"
BROWSER_FILE = ETC_DIR / "browser"
# Operator opt-in (root-owned, created by hand or by provisioning on request): when this file
# exists programd may start the program browser with --no-sandbox if its sandbox cannot start.
ALLOW_NO_SANDBOX_FILE = ETC_DIR / "allow-no-sandbox"
PROGRAMS_ETC_DIR = ETC_DIR / "programs"

DB_NAME = "grid.db"
SHARED_BRAIN_SUBDIR = "brain/shared"

# --- network --------------------------------------------------------------------------------
SERVER_PORT = 7717
DEFAULT_BIND = "0.0.0.0"     # what provision.sh writes on a VM (127.0.0.1 under WSL); the server alone defaults to 127.0.0.1
DISPLAY_BASE = 10          # first display number handed out by the server
CDP_PORT_BASE = 9300       # CDP_PORT = CDP_PORT_BASE + DISPLAY_NUM
DEFAULT_GEOMETRY = "1440x900"

# --- per-program state (relative to the program's home) ----------------------------------------------
STATE_DIRNAME = ".cybertron"
TERMINAL_LOG_NAME = "terminal.log"
CHROME_PROFILE_NAME = "chrome-profile"
INBOX_NAME = "inbox"
JOBS_NAME = "jobs"

# --- systemd --------------------------------------------------------------------------------
UNIT_SERVER = "cybertron.service"
UNIT_FIREWALL = "cybertron-firewall.service"
UNIT_DESKTOP_TEMPLATE = "cybertron-desktop@{slug}.service"
UNIT_PROGRAMD_TEMPLATE = "cybertron-programd@{slug}.service"

# Browser binaries tried, in order, when /etc/cybertron/browser is missing or stale.
BROWSER_FALLBACKS = ("google-chrome-stable", "chromium", "chromium-browser")


def valid_slug(slug: str) -> bool:
    return isinstance(slug, str) and bool(SLUG_RE.match(slug))


def program_user(slug: str) -> str:
    return f"{PROGRAM_USER_PREFIX}{slug}"


def program_home(slug: str) -> Path:
    return Path("/home") / program_user(slug)


def program_conf(slug: str) -> Path:
    """/etc/cybertron/programs/<slug>.conf — DISPLAY_NUM=, CDP_PORT=, GEOMETRY=, INTERNET="""
    return PROGRAMS_ETC_DIR / f"{slug}.conf"


def program_env(slug: str) -> Path:
    """/etc/cybertron/programs/<slug>.env — KEY=value secrets for the program's resources."""
    return PROGRAMS_ETC_DIR / f"{slug}.env"


def program_env_run(slug: str) -> Path:
    """/run/cybertron-env/<slug>.env — the same since they are kept in memory only. Used when it exists."""
    return RUN_DIR.with_name(RUN_DIR.name + "-env") / f"{slug}.env"


def program_run_dir(slug: str) -> Path:
    return RUN_DIR / slug


def vnc_socket(slug: str) -> Path:
    return program_run_dir(slug) / "vnc.sock"


def programd_socket(slug: str) -> Path:
    return program_run_dir(slug) / "programd.sock"


def cdp_port(display_num: int) -> int:
    return CDP_PORT_BASE + int(display_num)


def desktop_unit(slug: str) -> str:
    return UNIT_DESKTOP_TEMPLATE.format(slug=slug)


def programd_unit(slug: str) -> str:
    return UNIT_PROGRAMD_TEMPLATE.format(slug=slug)


def program_data_dir(slug: str, data_dir: Path | None = None) -> Path:
    """<data>/programs/<slug> — holds brain/*.md for the program (server side)."""
    return (data_dir or DATA_DIR) / "programs" / slug


def program_brain_dir(slug: str, data_dir: Path | None = None) -> Path:
    return program_data_dir(slug, data_dir) / "brain"


def shared_brain_dir(data_dir: Path | None = None) -> Path:
    return (data_dir or DATA_DIR) / "brain" / "shared"


def state_dir(home: Path) -> Path:
    return Path(home) / STATE_DIRNAME


def terminal_log(home: Path) -> Path:
    return state_dir(home) / TERMINAL_LOG_NAME


def chrome_profile(home: Path) -> Path:
    return state_dir(home) / CHROME_PROFILE_NAME


def inbox_dir(home: Path) -> Path:
    return state_dir(home) / INBOX_NAME


def jobs_dir(home: Path) -> Path:
    return state_dir(home) / JOBS_NAME


def parse_kv_file(path: Path) -> dict[str, str]:
    """Parse a KEY=value file (conf/env). Ignores blanks and # comments; strips one layer of
    matching quotes. Missing/unreadable file -> {}."""
    out: dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            out[key] = value
    return out


_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def parse_env_text_raw(text: str) -> dict[str, str]:
    """Parse the text of a program's resource env file (`<slug>.env`): one `KEY=value` per line,
    the value taken VERBATIM after the first `=` — no trimming, no quote removal, no comment
    or `export` handling — so a secret reaches the program's shell exactly as the user stored it.
    Lines without a valid KEY (which covers blank lines and comments) are ignored."""
    out: dict[str, str] = {}
    for line in text.split("\n"):          # not splitlines(): \x85, U+2028 etc. are value characters
        if line.endswith("\r"):
            line = line[:-1]
        key, sep, value = line.partition("=")
        if not sep or not _ENV_KEY_RE.match(key) or "\x00" in value:
            continue
        out[key] = value
    return out


def parse_env_file_raw(path: Path) -> dict[str, str]:
    """parse_env_text_raw() of a file. Missing/unreadable file -> {}. Bytes that are not UTF-8
    survive the round trip into a child environment (surrogateescape)."""
    try:
        text = Path(path).read_bytes().decode("utf-8", "surrogateescape")
    except OSError:
        return {}
    return parse_env_text_raw(text)
