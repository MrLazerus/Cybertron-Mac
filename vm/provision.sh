#!/usr/bin/env bash
# Cybertron VM provisioning. Run as root on Ubuntu 24.04 (server or desktop
# image, bare VM or WSL2 with systemd; amd64 or arm64):
#
#     sudo bash vm/provision.sh [options]
#
# Idempotent and non-interactive: safe to re-run after every update.
#
# An installation this build does not recognise (Cybertron data without the
# record /etc/cybertron/layout) is refused before anything is changed;
# --uninstall still works there.
#
# What is installed is recorded in /opt/cybertron/VERSION.json. A folder with an
# older version is refused before anything is changed (see --allow-downgrade).
# Do not change the grid by hand while this script runs.
#
# Options
#   --port N            control server port (default 7717, kept on re-runs)
#   --bind ADDR         bind address (kept on re-runs). Default: 127.0.0.1 under
#                       WSL (Windows reaches it through localhost forwarding),
#                       0.0.0.0 on any other VM.
#                       Lima guest (macOS launcher, mac/cybertron): always
#                       --bind 127.0.0.1; Lima forwards only that port to the
#                       Mac's 127.0.0.1.
#   --auth MODE         none (default) | password. none = the UI has no login and
#                       opens straight into the grid; who can reach its port is
#                       the access control (see --allow-from). password = the
#                       admin password + setup token of earlier versions, for
#                       people who open the UI to a LAN. Kept on re-runs.
#   --allow-from LIST   comma separated IPs / CIDRs that may reach the UI besides
#                       this machine itself (CYBERTRON_ALLOW_FROM; enforced by the
#                       nft table and by the server). Only matters when the bind
#                       address is not loopback. Default on the first run: the
#                       SSH client this is run from (the Windows host installing
#                       it), otherwise the VM's directly connected private IPv4
#                       subnets. An existing value is only replaced by this
#                       option. "" = this machine only.
#   --allow-from-default LIST
#                       like --allow-from, but only used when nothing is
#                       configured yet (the Windows installer passes the address
#                       it connects from). Empty = detect as described above.
#   --browser KIND      auto (default) | chrome | chromium | none
#   --with-node         also install nodejs + npm for the programs
#   --skip-packages     do not touch apt (fast re-deploy of code and units)
#   --restart-programs      also restart every program desktop (closes their browsers).
#                       The tool daemons (programd) of running programs are ALWAYS
#                       restarted so they run the new code; desktops and
#                       browsers survive that.
#   --no-start          install everything but do not (re)start any service
#   --allow-no-sandbox  let programs run their browser with --no-sandbox when the
#                       browser sandbox cannot start (creates
#                       /etc/cybertron/allow-no-sandbox; delete the file to undo)
#   --wsl-keep-windows-drives
#                       WSL only, NOT recommended: keep Windows interop and the
#                       Windows drives (/mnt/c). Every program can then read and
#                       write your Windows files and run Windows programs as you.
#                       Without it /etc/wsl.conf gets [interop] enabled=false,
#                       appendWindowsPath=false and [automount] enabled=false.
#   --wsl-keep-gpu      WSL only: keep the Windows GPU and its libraries for this
#                       distribution, for something you installed in it yourself.
#                       Programs get no GPU either way. Without it /etc/wsl.conf gets
#                       [gpu] enabled=false and [automount] ldconfig=false. Kept on
#                       re-runs (/etc/cybertron/allow-wsl-gpu; delete the file to undo)
#   --web-updates on|off
#                       may a newer release be installed from the web, by whoever can
#                       use the UI? Off until it is switched on, here or with the switch
#                       in Settings > Updates. Kept on re-runs (CYBERTRON_WEB_UPDATES).
#                       Only signed releases are accepted. Refused while it is locked
#                       (gridctl feature-lock web-updates).
#   --replace-release-key SHA256:...[,SHA256:...]
#                       take over the updater and the release keys of this folder.
#                       Without it, a run of this script never replaces installed keys,
#                       and the updater only when it is damaged. The fingerprints must be
#                       exactly those of the keys in vm/release-signers; compare them
#                       with the published ones.
#   --uninstall         remove Cybertron from this machine: all programs (accounts
#                       and homes), the server and its data, units and rules.
#                       apt packages and /etc/wsl.conf are left alone. An installation
#                       from before the first published version named the accounts of
#                       its programs bot-<name>: these are locked and listed at the
#                       end, and they keep their homes.
#   --remove-old-programs
#                       with --uninstall: delete the accounts bot-<name> as well, with
#                       every file in their homes.
#   --allow-downgrade   install this folder although its version is older than the
#                       installed one. The older version may not understand the
#                       database and settings of the newer one.
#   --allow-unsupported continue on something other than Ubuntu 24.04
#   -h, --help
# Options for VERSION.json. The launchers pass the first two. All three are
# ignored when the installed copy (/opt/cybertron/vm/provision.sh) is run.
#   --source-commit SHA the commit this folder was made from (40 hex digits, with
#                       -dirty when files were changed since). Default: what git
#                       says about the folder, or vm/COMMIT in a downloaded archive.
#   --launcher KIND:VERSION
#                       the launcher on the host: mac:<version> or
#                       windows:<version>. Default: the recorded one is kept.
#   --release-date TIME release date of a published release, in UTC
#                       (2027-01-01T00:00:00Z). Not for installations from a folder.
#
# Exit codes: 0 ok, 1 error (also: an installation this build does not
# recognise, or a newer one - nothing was changed), 3 systemd is not
# running yet (WSL: restart the distro with `wsl --terminate <distro>` and run
# again).
# WSL: a changed /etc/wsl.conf applies when the distribution restarts
# (`wsl --terminate <distro>` or `wsl --shutdown` from Windows). Until then
# provisioning succeeds (exit 0) but program desktops refuse to start.
set -Eeuo pipefail

export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=a
export NEEDRESTART_SUSPEND=1
export APT_LISTCHANGES_FRONTEND=none
export LC_ALL=C
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
umask 022

INSTALL_DIR=/opt/cybertron
ETC_DIR=/etc/cybertron
DATA_DIR=/var/lib/cybertron
ENV_FILE="$ETC_DIR/cybertron.env"

OPT_PORT=""
OPT_BIND=""
OPT_BROWSER=auto
OPT_NODE=0
OPT_SKIP_PACKAGES=0
OPT_RESTART_PROGRAMS=0
OPT_NO_START=0
OPT_ALLOW_UNSUPPORTED=0
OPT_ALLOW_NO_SANDBOX=0
OPT_WSL_KEEP=0
OPT_WSL_KEEP_GPU=0
OPT_UNINSTALL=0
OPT_REMOVE_OLD=0
OPT_AUTH=""
OPT_ALLOW_FROM=""
OPT_ALLOW_FROM_SET=0
OPT_ALLOW_HINT=""
OPT_ALLOW_DOWNGRADE=0
OPT_SOURCE_COMMIT=""
OPT_LAUNCHER=""
OPT_RELEASE_DATE=""
OPT_WEB_UPDATES=""
OPT_REPLACE_KEY=""

log()  { printf '\033[1;36m[cybertron]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[cybertron] WARNING:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31m[cybertron] ERROR:\033[0m %s\n' "$*" >&2; exit 1; }
on_err() {
    local status=$?
    printf '\033[1;31m[cybertron] ERROR:\033[0m provisioning failed at line %s (exit %s): %s\n' \
        "$1" "$status" "$2" >&2
    exit "$status"
}
trap 'on_err "$LINENO" "$BASH_COMMAND"' ERR

usage() { sed -n '2,/^set -Eeuo pipefail$/p' "${BASH_SOURCE[0]}" | sed -e '$d' -e 's/^# \{0,1\}//'; }
need_value() { [ -n "$2" ] || die "$1 needs a value"; }

while [ $# -gt 0 ]; do
    case "$1" in
        --port) OPT_PORT="${2:-}"; shift 2 ;;
        --port=*) OPT_PORT="${1#*=}"; shift ;;
        --bind) OPT_BIND="${2:-}"; shift 2 ;;
        --bind=*) OPT_BIND="${1#*=}"; shift ;;
        --auth) OPT_AUTH="${2:-}"; shift 2 ;;
        --auth=*) OPT_AUTH="${1#*=}"; shift ;;
        --allow-from) [ $# -ge 2 ] || die "--allow-from needs a value (\"\" = this machine only)"
                      OPT_ALLOW_FROM="$2"; OPT_ALLOW_FROM_SET=1; shift 2 ;;
        --allow-from=*) OPT_ALLOW_FROM="${1#*=}"; OPT_ALLOW_FROM_SET=1; shift ;;
        --allow-from-default) OPT_ALLOW_HINT="${2:-}"; shift; [ $# -gt 0 ] && shift ;;
        --allow-from-default=*) OPT_ALLOW_HINT="${1#*=}"; shift ;;
        --browser) OPT_BROWSER="${2:-}"; shift 2 ;;
        --browser=*) OPT_BROWSER="${1#*=}"; shift ;;
        --with-node) OPT_NODE=1; shift ;;
        --skip-packages) OPT_SKIP_PACKAGES=1; shift ;;
        --restart-programs) OPT_RESTART_PROGRAMS=1; shift ;;
        --no-start) OPT_NO_START=1; shift ;;
        --allow-unsupported) OPT_ALLOW_UNSUPPORTED=1; shift ;;
        --allow-no-sandbox) OPT_ALLOW_NO_SANDBOX=1; shift ;;
        --wsl-keep-windows-drives) OPT_WSL_KEEP=1; shift ;;
        --wsl-keep-gpu) OPT_WSL_KEEP_GPU=1; shift ;;
        --uninstall) OPT_UNINSTALL=1; shift ;;
        --remove-old-programs) OPT_REMOVE_OLD=1; shift ;;
        --allow-downgrade) OPT_ALLOW_DOWNGRADE=1; shift ;;
        --source-commit) need_value "$1" "${2:-}"; OPT_SOURCE_COMMIT="$2"; shift 2 ;;
        --source-commit=*) need_value "${1%%=*}" "${1#*=}"; OPT_SOURCE_COMMIT="${1#*=}"; shift ;;
        --launcher) need_value "$1" "${2:-}"; OPT_LAUNCHER="$2"; shift 2 ;;
        --launcher=*) need_value "${1%%=*}" "${1#*=}"; OPT_LAUNCHER="${1#*=}"; shift ;;
        --release-date) need_value "$1" "${2:-}"; OPT_RELEASE_DATE="$2"; shift 2 ;;
        --release-date=*) need_value "${1%%=*}" "${1#*=}"; OPT_RELEASE_DATE="${1#*=}"; shift ;;
        --web-updates) need_value "$1" "${2:-}"; OPT_WEB_UPDATES="$2"; shift 2 ;;
        --web-updates=*) need_value "${1%%=*}" "${1#*=}"; OPT_WEB_UPDATES="${1#*=}"; shift ;;
        --replace-release-key) need_value "$1" "${2:-}"; OPT_REPLACE_KEY="$2"; shift 2 ;;
        --replace-release-key=*) need_value "${1%%=*}" "${1#*=}"; OPT_REPLACE_KEY="${1#*=}"; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown option: $1 (see --help)" ;;
    esac
done

if [ -n "$OPT_PORT" ]; then
    [[ "$OPT_PORT" =~ ^[0-9]{1,5}$ ]] && [ "$OPT_PORT" -ge 1 ] && [ "$OPT_PORT" -le 65535 ] \
        || die "--port must be an integer between 1 and 65535"
fi
if [ -n "$OPT_BIND" ]; then
    [[ "$OPT_BIND" =~ ^[0-9A-Fa-f:.]{2,45}$ ]] || die "--bind must be an IPv4 or IPv6 address"
fi
case "$OPT_AUTH" in ""|none|password) ;; *) die "--auth must be none or password" ;; esac
OPT_ALLOW_FROM="${OPT_ALLOW_FROM// /}"
OPT_ALLOW_HINT="${OPT_ALLOW_HINT// /}"
OPT_ALLOW_HINT="${OPT_ALLOW_HINT%%\%*}"
case "$OPT_ALLOW_HINT" in 127.*|::1) OPT_ALLOW_HINT="" ;; esac
[[ "$OPT_ALLOW_HINT" =~ ^[0-9A-Fa-f:./,]*$ ]] || OPT_ALLOW_HINT=""
[[ "$OPT_ALLOW_FROM" =~ ^[0-9A-Fa-f:./,]*$ ]] \
    || die "--allow-from must be a comma separated list of IP addresses or CIDRs (e.g. 192.168.1.20,10.0.0.0/24)"
case "$OPT_BROWSER" in auto|chrome|chromium|none) ;; *) die "--browser must be auto, chrome, chromium or none" ;; esac
# These three end up in VERSION.json as they are: nothing that JSON would need to escape gets through.
if [ -n "$OPT_SOURCE_COMMIT" ]; then
    [[ "$OPT_SOURCE_COMMIT" =~ ^[0-9a-f]{40}(-dirty)?$ ]] \
        || die "--source-commit must be a full commit (40 lower-case hex digits), with -dirty for changed files"
fi
if [ -n "$OPT_LAUNCHER" ]; then
    [[ "$OPT_LAUNCHER" =~ ^(mac|windows):[0-9][0-9A-Za-z.+-]{0,31}$ ]] \
        || die "--launcher must be mac:<version> or windows:<version>"
fi
if [ -n "$OPT_RELEASE_DATE" ]; then
    [[ "$OPT_RELEASE_DATE" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]] \
        || die "--release-date must be a UTC time like 2027-01-01T00:00:00Z"
fi
case "$OPT_WEB_UPDATES" in ""|on|off) ;; *) die "--web-updates must be on or off" ;; esac
if [ "$OPT_WEB_UPDATES" = on ] && [ -e "$ETC_DIR/lock-web-updates" ]; then
    die "upgrades from the web are locked on this computer. Unlock them first: sudo $INSTALL_DIR/vm/gridctl feature-lock web-updates off"
fi
[ "$OPT_REMOVE_OLD" -eq 0 ] || [ "$OPT_UNINSTALL" -eq 1 ] || die "--remove-old-programs only works together with --uninstall"
if [ -n "$OPT_REPLACE_KEY" ]; then
    [[ "$OPT_REPLACE_KEY" =~ ^SHA256:[A-Za-z0-9+/]{43}(,SHA256:[A-Za-z0-9+/]{43})*$ ]] \
        || die "--replace-release-key must be the fingerprint of the key (SHA256:...), or several with commas"
fi

# ---------------------------------------------------------------------------
# 0. preflight
# ---------------------------------------------------------------------------
[ "$(id -u)" -eq 0 ] || die "run as root: sudo bash $0"

# >>> layout_guard
# The layout of an installation: the names of the programs' accounts, units,
# group, paths and database tables. Every run of this script records it in
# $ETC_DIR/layout, first thing on a fresh machine. Cybertron data without
# such a record is an installation this build does not recognise: it stops
# before anything is changed. --uninstall does not use this guard.
LAYOUT_VERSION=2
LAYOUT_FILE="$ETC_DIR/layout"

layout_guard() {
    local found
    if [ -e "$LAYOUT_FILE" ]; then
        found="$(head -n 1 "$LAYOUT_FILE" 2>/dev/null | tr -d '[:space:]')" || found=""
        [ "$found" = "$LAYOUT_VERSION" ] && return 0
        die "This grid was set up by a different Cybertron build (layout '${found:-?}' in $LAYOUT_FILE, this build uses layout $LAYOUT_VERSION), which this build cannot update in place. Nothing on this machine was changed."
    fi
    if [ -e "$ETC_DIR" ] || [ -L "$ETC_DIR" ] || [ -e "$DATA_DIR/grid.db" ]; then
        die "This machine has a Cybertron installation this build does not recognise; remove it (uninstall) and install fresh. Nothing was changed."
    fi
    return 0
}

layout_mark() {
    install -d -m 0755 "$ETC_DIR"
    if [ "$(head -n 1 "$LAYOUT_FILE" 2>/dev/null)" != "$LAYOUT_VERSION" ]; then
        printf '%s\n' "$LAYOUT_VERSION" > "$LAYOUT_FILE.new"
        chmod 0644 "$LAYOUT_FILE.new"
        mv -f "$LAYOUT_FILE.new" "$LAYOUT_FILE"
    fi
}
# <<< layout_guard

# >>> version_record
# What is installed: $INSTALL_DIR/VERSION.json. It is written into the new code
# before that replaces the old code, so the two always change together.
# downgrade_guard refuses code that is older than what is installed, before
# anything is changed. --uninstall does not use it.
VERSION_FILE="$INSTALL_DIR/VERSION.json"

# version_of DIR: the version of the code in DIR; empty when it cannot be read.
version_of() {
    local file="$1/server/cybertron/__init__.py" found
    [ -f "$file" ] || return 0
    found="$(sed -n '/^__version__ = "/{s/^__version__ = "\([^"]*\)".*/\1/p;q;}' "$file")"
    if [[ "$found" =~ ^[0-9][0-9A-Za-z.+-]{0,31}$ ]]; then printf '%s' "$found"; fi
}

# recorded version|launcher: that value of the installed VERSION.json (launcher
# as KIND:VERSION); empty when there is none or it is not well-formed.
recorded() {
    [ -f "$VERSION_FILE" ] || return 0
    python3 -I -c '
import json, re, sys
version = re.compile("[0-9][0-9A-Za-z.+-]{0,31}")
try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        record = json.load(handle)
    if sys.argv[2] == "launcher":
        kind, value = record["launcher"]["kind"], record["launcher"]["version"]
        if kind in ("mac", "windows") and version.fullmatch(value):
            print(kind + ":" + value)
    elif version.fullmatch(record["version"]):
        print(record["version"])
except (OSError, ValueError, KeyError, TypeError):
    pass
' "$VERSION_FILE" "$1" 2>/dev/null || true
}

# version_older A B: true when A is older than B. Only the numbers count, so
# 0.2.0-rc1 and 0.2.0 are the same version here.
version_older() {
    awk -v a="$1" -v b="$2" 'BEGIN {
        sub(/[^0-9.].*$/, "", a); sub(/[^0-9.].*$/, "", b)
        na = split(a, x, "."); nb = split(b, y, "."); n = na > nb ? na : nb
        for (i = 1; i <= n; i++) {
            if (x[i] + 0 < y[i] + 0) exit 0
            if (x[i] + 0 > y[i] + 0) exit 1
        }
        exit 1
    }'
}

CHECKED_VERSION=""      # what downgrade_guard looked at; version_record_write compares
downgrade_guard() {
    local new old
    [ "$SRC_DIR" != "$INSTALL_DIR" ] || return 0    # a run of the installed copy
    new="$(version_of "$SRC_DIR")"
    [ -n "$new" ] || die "cannot read the version of this Cybertron folder ($SRC_DIR/server/cybertron/__init__.py); the folder is incomplete. Nothing on this machine was changed."
    CHECKED_VERSION="$new"
    old="$(recorded version)"
    [ -n "$old" ] || old="$(version_of "$INSTALL_DIR")"
    if [ -z "$old" ]; then
        # nothing installed yet, or a grid whose code is damaged or gone, which this run repairs
        if [ -e "$INSTALL_DIR" ] || [ -e "$DATA_DIR/grid.db" ]; then
            warn "the version of the installed grid cannot be read; not checked whether this folder ($new) is older"
        fi
        return 0
    fi
    version_older "$new" "$old" || return 0
    if [ "$OPT_ALLOW_DOWNGRADE" -eq 1 ]; then
        warn "replacing version $old with the older version $new, as requested"
        return 0
    fi
    die "This Cybertron folder has version $new, but the newer version $old is installed. The older version may not understand the database and settings of the newer one. The installed grid was not changed. Use an up-to-date folder, or repeat the command with --allow-downgrade (Windows installer: -AllowDowngrade)."
}

# source_commit: the commit $SRC_DIR was made from, with -dirty when files were
# changed since; "unknown" when that cannot be told. Git writes nothing in the
# user's folder (not even a refreshed index), and when it refuses, for example
# because the folder belongs to somebody else, the answer is "unknown". It does
# follow that checkout's own configuration, filters included: like this script,
# which comes from the same folder, that runs as root.
# Only for $(source_commit): there a git that fails is an answer, not an error.
source_commit() {
    local found="" changes=""
    trap - ERR
    if [ -n "$OPT_SOURCE_COMMIT" ]; then
        found="$OPT_SOURCE_COMMIT"
    elif [ -e "$SRC_DIR/.git" ]; then
        if found="$(git --no-optional-locks -C "$SRC_DIR" rev-parse --verify HEAD 2>/dev/null)" &&
            changes="$(git --no-optional-locks -c core.fsmonitor=false -C "$SRC_DIR" status --porcelain --untracked-files=normal 2>/dev/null)"; then
            [ -z "$changes" ] || found="$found-dirty"
        else
            found=""
        fi
    elif [ -f "$SRC_DIR/vm/COMMIT" ]; then
        # filled in by git when it makes an archive (export-subst in .gitattributes)
        found="$(tr -d '[:space:]' < "$SRC_DIR/vm/COMMIT")"
    fi
    [[ "$found" =~ ^[0-9a-f]{40}(-dirty)?$ ]] || found=unknown
    printf '%s' "$found"
}

# version_record_write DIR: writes DIR/VERSION.json for the code in DIR, the copy
# of $SRC_DIR that is about to be installed. Every value was checked against a
# pattern without quotes or backslashes.
version_record_write() {
    local version commit launcher edition=windows origin=source released=null
    chmod go-w "$1"             # tar gave it the mode of the source folder
    version="$(version_of "$1")"
    if [ "$version" != "$CHECKED_VERSION" ]; then
        # minutes have passed since downgrade_guard
        rm -rf "$1"
        die "the Cybertron folder $SRC_DIR changed while this script was running (version $CHECKED_VERSION before, ${version:-unreadable} now). The installed code was not replaced. Run this again."
    fi
    commit="$(source_commit)"
    # the repository the code came from, not the machine it runs on
    if grep -qs '"edition": *"mac"' "$1/vm/release.json"; then edition=mac; fi
    if [ -n "$OPT_RELEASE_DATE" ]; then origin=release; released="\"$OPT_RELEASE_DATE\""; fi
    launcher="$OPT_LAUNCHER"
    [ -n "$launcher" ] || launcher="$(recorded launcher)"
    if [ -n "$launcher" ]; then
        launcher="{\"kind\": \"${launcher%%:*}\", \"version\": \"${launcher#*:}\"}"
    else
        launcher=null
    fi
    rm -rf "$1/VERSION.json"    # a folder copied from an installation has one
    {
        printf '{"schema": 1, "edition": "%s", "version": "%s", "commit": "%s",\n' "$edition" "$version" "$commit"
        printf ' "source": "%s", "installed_at": "%s", "released_at": %s,\n' "$origin" "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$released"
        printf ' "launcher": %s}\n' "$launcher"
    } > "$1/VERSION.json"
    chmod 0644 "$1/VERSION.json"
}
# <<< version_record

# >>> updater
# Upgrades from the web (SPEC section 12) are done by vm/cybertron-update. It runs
# from a folder of its own, the trust root, which also holds the release keys this
# machine accepts. Running this script by hand puts one there when there is none,
# and leaves one that works alone; only --replace-release-key changes the keys.
# The updater runs this script too, with CYBERTRON_UPDATE_RUN=1 in the environment.
# Then none of this applies: the updater looks after itself.
TRUST_DIR=/usr/local/lib/cybertron-update
UPDATE_DIR=/var/lib/cybertron-update
UPDATE_UNITS="cybertron-update.service cybertron-update-boot.service cybertron-update-recover.service"

by_updater() { [ "${CYBERTRON_UPDATE_RUN:-}" = 1 ]; }

# updater COMMAND: with the installed updater, or this folder's when there is none that
# works. A damaged one must not keep anybody from repairing the grid by hand.
updater() {
    local script="$TRUST_DIR/current/cybertron-update" copy="" code=0
    if ! python3 -I "$script" --self-check >/dev/null 2>&1; then
        # A copy, because a part of it runs as the user cybertron, who often cannot read
        # this folder: the installers unpack it where only root can. Not in $TMPDIR, which
        # can be like that too.
        copy="$(mktemp -d /tmp/cybertron-update.XXXXXXXX)" || return 1
        script="$copy/cybertron-update"
        install -m 0644 "$SRC_DIR/vm/cybertron-update" "$SRC_DIR/common/cybertron_common/release.py" "$copy/" \
            && chmod 0755 "$copy" || code=$?
    fi
    if [ "$code" -eq 0 ]; then python3 -I "$script" "$@" || code=$?; fi
    if [ -n "$copy" ]; then rm -rf "$copy"; fi
    return "$code"
}

# Before anything is changed: not while an upgrade is at work or, early in a start of
# the machine, about to be put in order, and the keys to take over must be the ones
# that were named.
update_guard() {
    local unit state
    if by_updater; then return 0; fi
    for unit in $UPDATE_UNITS; do
        state="$(systemctl show -p ActiveState --value "$unit" 2>/dev/null || true)"
        case "$state" in
            ""|inactive|failed) ;;
            *) die "an upgrade of Cybertron is running right now ($unit). Nothing was changed. Run this again when it has finished; journalctl -u $unit -f shows what it does." ;;
        esac
        # a unit that waits for its turn is still "inactive"
        if [ -e "$UPDATE_DIR/in-progress.json" ]; then
            state="$(systemctl show -p Job --value "$unit" 2>/dev/null || true)"
            case "$state" in
                ""|0) ;;
                *) die "an interrupted upgrade of Cybertron is about to be put in order ($unit). Nothing was changed. Run this again when that has finished; journalctl -u $unit -f shows what it does." ;;
            esac
        fi
    done
    if [ -n "$OPT_REPLACE_KEY" ]; then
        python3 -I "$SRC_DIR/vm/cybertron-update" trust-check "$OPT_REPLACE_KEY" \
            || die "the release keys were not replaced. Nothing was changed."
    fi
}

# An upgrade was interrupted while it was going back to the old version: its work on
# the database is finished first. Otherwise the code installed here could end up with
# a database it does not know, or with none.
update_begin() {
    if by_updater || [ ! -e "$UPDATE_DIR/status.json" ]; then return 0; fi
    updater manual-begin || die "an upgrade was interrupted, and the database of this grid could not be put back in place (the reason is above). Cybertron was not installed, and the server stays off. If the files in /var/lib/cybertron/update are gone, first put another copy in place: delete grid.db-wal and grid.db-shm in /var/lib/cybertron and in its folder update/replaced, and put one of yours, or update/previous.db from an earlier upgrade, there as grid.db, which the user cybertron must own. Then run this again."
}

# This installation takes the place of an interrupted upgrade: without this, the next
# start of the machine would put the version from before the upgrade back.
update_end() {
    if by_updater; then return 0; fi
    if [ -e "$UPDATE_DIR/status.json" ] && ! updater manual-end; then
        if [ -e "$UPDATE_DIR/in-progress.json" ]; then
            # The next start of the machine would put the database from before the upgrade back.
            # So nobody may work with this one until then.
            systemctl stop cybertron.service >/dev/null 2>&1 || true
            die "the record of an interrupted upgrade could not be removed (the reason is above). The server is off, because the next restart of this machine will undo this installation, and everything done until then would be lost. Run this again."
        fi
        warn "the record of an interrupted upgrade could not be closed (the reason is above), and the server may stay off. Run this again"
    fi
    python3 -I "$INSTALL_DIR/vm/cybertron-update" trust-install ${OPT_REPLACE_KEY:+--replace "$OPT_REPLACE_KEY"} \
        || warn "the updater was not installed (the reason is above); upgrades from the web are not possible, everything else works"
}
# <<< updater

# >>> ssh_rule
# No ssh logins for program accounts. A program could put a key into its own
# ~/.ssh/authorized_keys and log in over loopback: that session would run
# outside its units (their cgroup, ProtectProc=, private /tmp). Only when
# this machine has the drop-in directory of an OpenSSH server (Lima does).
#
# The rule stays whatever sshd says about its configuration. Without the rule it lets
# programs in; with a configuration that it refuses, it lets nobody in once it has to
# start. This script ends then, before the server and the programs start.
SSH_RULE_DIR=/etc/ssh/sshd_config.d
SSH_RULE="$SSH_RULE_DIR/50-cybertron.conf"
SSHD_RUN_DIR=/run/sshd

# ssh_check WHAT-IS-DONE: ends this script, with that sentence, when sshd refuses its configuration.
# 1 when the configuration is good, and sshd cannot start for another reason.
ssh_check() {
    local said=""
    [ -d "$SSH_RULE_DIR" ] || return 0
    command -v sshd >/dev/null 2>&1 || return 0
    # "sshd -t" also fails without this directory, whatever the configuration says. ssh.service
    # makes it, and on Ubuntu 24.04 only the first connection starts that service: after a start
    # of the machine the directory is missing until somebody has logged in. It can stay.
    [ -d "$SSHD_RUN_DIR" ] || mkdir -p -m 0755 "$SSHD_RUN_DIR" || true
    if said="$(trap - ERR; sshd -t 2>&1)"; then return 0; fi
    printf 'sshd -t: %s\n' "${said:-(it gave no reason)}" >&2
    # Only the configuration, without what else sshd needs to run, such as host keys (from OpenSSH 9.3
    # on). An sshd that does not know this option counts as one that refuses.
    if sshd -G >/dev/null 2>&1; then return 1; fi
    die "the ssh server of this machine does not accept its configuration. $1 To see what is wrong, run: sudo sshd -t. Repair it before you restart this machine, because nobody could log in over ssh after that."
}

ssh_rule() {
    local unit
    [ -d "$SSH_RULE_DIR" ] || return 0
    # In one step: a power loss must not leave half of it. sshd only reads names that end in .conf.
    cat > "$SSH_RULE.new" <<'SSHD'
# Cybertron: program accounts (group cybertron-programs) never log in over ssh.
DenyGroups cybertron-programs
SSHD
    chmod 0644 "$SSH_RULE.new"
    mv -f "$SSH_RULE.new" "$SSH_RULE"
    ssh_check "The rule that keeps programs from logging in over ssh stays in place." \
        || warn "the ssh server of this machine cannot start at the moment. To see why, run: sudo sshd -t. The rule that keeps programs from logging in over ssh is in place for when it can."
    [ "$OPT_NO_START" -eq 0 ] || return 0
    # An ssh server that is not running reads the rule when it starts.
    for unit in ssh.service sshd.service; do
        systemctl is-active --quiet "$unit" 2>/dev/null || continue
        # (a restart while "sshd -t" finds something would end an ssh server that still works)
        systemctl reload "$unit" >/dev/null 2>&1 \
            || die "the ssh server of this machine did not take over the rule that keeps programs from logging in over ssh. First repair what this command reports, if anything: sudo sshd -t. Then run: sudo systemctl restart $unit. Then try again."
        break
    done
}
# <<< ssh_rule

# >>> old_programs
# An installation from before the first published version named the accounts of its
# programs bot-<name>, in the group ngbots. This build cannot use them, and --uninstall
# is how such an installation is removed. There can be work in their homes that somebody
# wants to keep, so the accounts stay, locked, unless --remove-old-programs is given.
OLD_GROUP=ngbots
PASSWD_FILE=/etc/passwd

# old_programs: the names of these accounts. Everything has to fit, because they may be deleted.
old_programs() {
    local name home
    while IFS=: read -r name _ _ _ _ home _; do
        [[ "$name" =~ ^bot-[a-z][a-z0-9-]{0,23}$ ]] && [ "$home" = "/home/$name" ] || continue
        id -nG "$name" 2>/dev/null | tr ' ' '\n' | grep -qx "$OLD_GROUP" || continue
        printf '%s\n' "$name"
    done < "$PASSWD_FILE"
}

# Called while the firewall is still there: nothing of them may be running without it.
old_programs_lock() {
    local name
    for name in $(old_programs); do
        # First, so that nothing new starts. An account that has expired cannot log in, not even
        # with a key, and cron runs nothing for it.
        if usermod --expiredate 1 "$name" >/dev/null 2>&1; then
            log "locked the account $name, a program of an older version"
        else
            warn "could not lock the account $name"
        fi
        # until nothing is left: userdel refuses an account that still has a process
        for _ in {1..25}; do
            pkill -KILL -U "$name" >/dev/null 2>&1 || break
            sleep 0.2
        done
    done
}

old_programs_end() {
    local name kept=""
    for name in $(old_programs); do
        if [ "$OPT_REMOVE_OLD" -eq 1 ]; then
            log "deleting $name, a program of an older version (account and home)"
            if userdel --remove "$name" >/dev/null 2>&1; then continue; fi
            if ! id -u "$name" >/dev/null 2>&1; then
                warn "the account $name is deleted, but not all of its files: see /home/$name"
                continue
            fi
            warn "could not remove the account $name"
        fi
        kept="$kept $name"
    done
    if [ -z "$kept" ]; then
        if [ -z "$(getent group "$OLD_GROUP" 2>/dev/null | cut -d: -f4)" ]; then
            groupdel "$OLD_GROUP" >/dev/null 2>&1 || true
        fi
        return 0
    fi
    # Not "run this again with --remove-old-programs": by then there can be a new grid here.
    log "Kept: the accounts of programs from an older version, with their files in /home:$kept."
    log "Cybertron does not use them any more. To delete one of them with all its files: sudo userdel --remove <account>"
}
# <<< old_programs

# --- uninstall ---------------------------------------------------------------
do_uninstall() {
    local conf slug unit link masked_uids uid
    log "removing Cybertron from this machine"
    # first: a running upgrade would put things back, and gridctl deletes no programs
    # while there is one
    for unit in $UPDATE_UNITS; do systemctl disable --now "$unit" >/dev/null 2>&1 || true; done
    rm -rf "$UPDATE_DIR"
    # the uids whose systemd user manager gridctl masked (read before
    # $ETC_DIR, which holds that record, is removed)
    masked_uids="$(grep -sxE '[0-9]+' "$ETC_DIR/masked-user-managers" | sort -u || true)"
    systemctl disable --now cybertron-firewall-check.timer >/dev/null 2>&1 || true
    systemctl stop cybertron.service >/dev/null 2>&1 || true
    if [ -x "$INSTALL_DIR/vm/gridctl" ]; then
        for conf in "$ETC_DIR"/programs/*.conf; do
            [ -f "$conf" ] || continue
            slug="$(basename "$conf" .conf)"
            log "deleting program $slug (account, home, desktop)"
            "$INSTALL_DIR/vm/gridctl" program-delete "$slug" >/dev/null || warn "could not delete program $slug completely"
        done
    fi
    # anything gridctl could not handle (broken conf files, a missing gridctl)
    for unit in $(systemctl list-units --all --plain --no-legend 'cybertron-desktop@*' 'cybertron-programd@*' 'cybertron-botd@*' 2>/dev/null | awk '{print $1}'); do
        # The tool daemon of an older version, see old_programs. When it stops, it leaves running what
        # its program had started, as root too if that had sudo.
        case "$unit" in
            cybertron-botd@*) systemctl kill --kill-whom=all --signal=KILL "$unit" >/dev/null 2>&1 || true ;;
        esac
        systemctl disable --now "$unit" >/dev/null 2>&1 || true
    done
    while IFS=: read -r slug _; do
        case "$slug" in program-*) ;; *) continue ;; esac
        id -nG "$slug" 2>/dev/null | tr ' ' '\n' | grep -qx cybertron-programs || continue
        pkill -KILL -U "$slug" >/dev/null 2>&1 || true
        userdel --remove "$slug" >/dev/null 2>&1 || warn "could not remove the account $slug"
    done < /etc/passwd
    old_programs_lock
    systemctl disable --now cybertron.service cybertron-firewall.service >/dev/null 2>&1 || true
    for unit in cybertron.service cybertron-firewall.service cybertron-firewall-check.service \
        cybertron-firewall-check.timer 'cybertron-desktop@.service' 'cybertron-botd@.service' 'cybertron-programd@.service' $UPDATE_UNITS; do
        rm -f "/etc/systemd/system/$unit"
    done
    rm -f /etc/systemd/system/systemd-resolved.service.d/cybertron.conf
    rmdir /etc/systemd/system/systemd-resolved.service.d 2>/dev/null || true
    # only the masks gridctl made (links to /dev/null), nothing else
    for uid in $masked_uids; do
        link="/etc/systemd/system/user@${uid}.service"
        if [ -L "$link" ] && [ "$(readlink "$link")" = /dev/null ]; then rm -f "$link"; fi
    done
    systemctl daemon-reload >/dev/null 2>&1 || true
    nft delete table inet cybertron >/dev/null 2>&1 || true
    for link in /run/systemd/resolve/io.systemd.Resolve /run/snapd.socket /run/snapd-snap.socket; do
        if [ -S "$link" ] && command -v setfattr >/dev/null 2>&1; then
            setfattr -x system.posix_acl_access "$link" >/dev/null 2>&1 || true
        elif [ -S "$link" ]; then
            python3 -c 'import os,sys
try: os.removexattr(sys.argv[1], "system.posix_acl_access")
except OSError: pass' "$link" >/dev/null 2>&1 || true
        fi
    done
    if [ -f /etc/apparmor.d/cybertron-chromium ]; then
        apparmor_parser -R /etc/apparmor.d/cybertron-chromium >/dev/null 2>&1 || true
        rm -f /etc/apparmor.d/cybertron-chromium
    fi
    rm -f /etc/sudoers.d/cybertron /etc/sudoers.d/cybertron-program-* /etc/sudoers.d/cybertron-bot-* /etc/tmpfiles.d/cybertron.conf \
        /etc/polkit-1/rules.d/49-cybertron.rules /etc/dbus-1/system.d/cybertron-offline.conf \
        /etc/ssh/sshd_config.d/50-cybertron.conf \
        /etc/opt/chrome/policies/managed/cybertron.json /etc/chromium/policies/managed/cybertron.json
    for link in /etc/cron.deny /etc/at.deny; do
        if [ -f "$link" ]; then
            sed -i -E '/^program-[a-z][a-z0-9-]{0,23}$/d' "$link"
            [ -s "$link" ] || rm -f "$link"
        fi
    done
    if [ -L /etc/binfmt.d/WSLInterop.conf ] && [ "$(readlink /etc/binfmt.d/WSLInterop.conf)" = /dev/null ]; then
        rm -f /etc/binfmt.d/WSLInterop.conf
    fi
    rm -rf "$ETC_DIR" "$DATA_DIR" /var/lib/cybertron-tmp /var/lib/cybertron-dev /var/lib/cybertron-snapshots /run/cybertron /run/cybertron-hostgpu /run/cybertron-env /run/cybertron-secrets "$INSTALL_DIR"
    # what an upgrade leaves: the version before, and the trust root
    rm -rf "$INSTALL_DIR.prev" "$INSTALL_DIR.prev.tmp" "$INSTALL_DIR.failed" "$INSTALL_DIR.reserve" "$TRUST_DIR"
    # and what a run of this script that was stopped leaves
    rm -rf "$INSTALL_DIR".new.[0-9]* "$INSTALL_DIR".old.[0-9]*
    if id -u cybertron >/dev/null 2>&1; then
        pkill -KILL -U cybertron >/dev/null 2>&1 || true
        userdel cybertron >/dev/null 2>&1 || warn "could not remove the account cybertron"
    fi
    getent group cybertron >/dev/null && { groupdel cybertron >/dev/null 2>&1 || true; }
    getent group cybertron-programs >/dev/null && { groupdel cybertron-programs >/dev/null 2>&1 || true; }
    log "Cybertron is removed. Left in place: apt packages (desktop, VNC, browser and its apt source), /etc/wsl.conf."
    old_programs_end
}
if [ "$OPT_UNINSTALL" -eq 1 ]; then
    trap - ERR
    set +e
    do_uninstall
    exit 0
fi

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
[ -f "$SRC_DIR/vm/gridctl" ] || die "cannot find vm/gridctl next to this script (SRC_DIR=$SRC_DIR)"

# An installation this build does not recognise: stop here, before anything
# (even /etc/wsl.conf) is touched. The same for a folder older than the
# installed version, and while an upgrade from the web is running. And when the ssh
# server could not be told to keep programs out: see ssh_rule.
layout_guard
downgrade_guard
update_guard
ssh_check "Cybertron needs it to keep programs from logging in over ssh.$(by_updater || printf ' Nothing was changed.')" \
    || true     # ssh_rule warns about that

OS_ID=""; OS_VERSION=""
if [ -r /etc/os-release ]; then
    OS_ID="$(. /etc/os-release && printf '%s' "${ID:-}")"
    OS_VERSION="$(. /etc/os-release && printf '%s' "${VERSION_ID:-}")"
fi
if [ "$OS_ID" != "ubuntu" ] || [ "$OS_VERSION" != "24.04" ]; then
    if [ "$OPT_ALLOW_UNSUPPORTED" -eq 1 ]; then
        warn "this is ${OS_ID:-unknown} ${OS_VERSION:-?}, not Ubuntu 24.04; continuing as requested"
    else
        die "Cybertron targets Ubuntu 24.04 (found ${OS_ID:-unknown} ${OS_VERSION:-?}). Use --allow-unsupported to try anyway."
    fi
fi

ARCH="$(dpkg --print-architecture)"
case "$ARCH" in amd64|arm64) ;; *) die "unsupported architecture: $ARCH (amd64 and arm64 only)" ;; esac

# The first thing written on this machine: the layout record (see layout_guard).
layout_mark

IS_WSL=0
if grep -qiE 'microsoft|wsl' /proc/sys/kernel/osrelease 2>/dev/null; then IS_WSL=1; fi

# >>> wsl_conf_set
# wsl_conf_set FILE SECTION KEY VALUE
# Set KEY=VALUE inside [SECTION] of an ini file such as /etc/wsl.conf. Scoped to
# the section ("enabled" exists in [interop] AND [automount]), replaces an
# existing value, never adds a second copy of the section, idempotent.
wsl_conf_set() {
    local file="$1" section="$2" key="$3" value="$4" tmp
    [ -e "$file" ] || : > "$file"
    tmp="$(mktemp)" || return 1
    if awk -v section="$section" -v key="$key" -v value="$value" '
        function trim(text) { gsub(/^[ \t]+|[ \t]+$/, "", text); return text }
        function flush_key() { if (inside && !done) { print key "=" value; done = 1 } }
        {
            line = $0
            sub(/\r$/, "", line)
            bare = trim(line)
            if (bare ~ /^\[.*\]$/) {
                flush_key()
                inside = (tolower(trim(substr(bare, 2, length(bare) - 2))) == tolower(section))
                print line
                next
            }
            if (inside && bare !~ /^[#;]/ && index(bare, "=") > 0 &&
                tolower(trim(substr(bare, 1, index(bare, "=") - 1))) == tolower(key)) {
                flush_key()
                next
            }
            print line
        }
        END {
            flush_key()
            if (!done) {
                if (NR > 0) print ""
                print "[" section "]"
                print key "=" value
            }
        }' "$file" > "$tmp"; then
        cmp -s "$tmp" "$file" || cat "$tmp" > "$file"
        rm -f "$tmp"
    else
        rm -f "$tmp"
        return 1
    fi
}
# <<< wsl_conf_set

# WSL: what still connects this distribution to the Windows host right now.
wsl_host_exposure() {
    local found=""
    if grep -qsx enabled /proc/sys/fs/binfmt_misc/WSLInterop /proc/sys/fs/binfmt_misc/WSLInterop-late; then
        found="Windows interop is enabled"
    fi
    if awk '$3 == "drvfs" || (($3 == "9p" || $3 == "virtiofs") && $4 ~ /aname=drvfs/) { hit = 1 } END { exit !hit }' /proc/mounts 2>/dev/null; then
        found="${found:+$found; }Windows drives are mounted"
    fi
    printf '%s' "$found"
}

WSL_GPU_CHANGED=0
if [ "$IS_WSL" -eq 1 ]; then
    # /etc/wsl.conf (read by WSL when the distribution starts):
    #  - systemd must run
    #  - Windows interop OFF: otherwise every Linux user, programs included, can start
    #    Windows programs as the signed-in Windows user (powershell.exe, or
    #    wsl.exe -u root straight back into this distribution)
    #  - Windows drives NOT mounted: /mnt/c is writable with the Windows user's rights
    wsl_conf_before="$(cat /etc/wsl.conf 2>/dev/null || true)"
    wsl_conf_set /etc/wsl.conf boot systemd true
    if [ "$OPT_WSL_KEEP" -eq 0 ]; then
        wsl_conf_set /etc/wsl.conf interop enabled false
        wsl_conf_set /etc/wsl.conf interop appendWindowsPath false
        wsl_conf_set /etc/wsl.conf automount enabled false
        # systemd-binfmt must not register the interop handler again either
        install -d -m 0755 /etc/binfmt.d
        ln -sfn /dev/null /etc/binfmt.d/WSLInterop.conf
    else
        warn "--wsl-keep-windows-drives: Windows interop and Windows drives stay available to EVERY program"
        wsl_conf_set /etc/wsl.conf interop enabled true
        wsl_conf_set /etc/wsl.conf interop appendWindowsPath true
        wsl_conf_set /etc/wsl.conf automount enabled true
        if [ -L /etc/binfmt.d/WSLInterop.conf ] && [ "$(readlink /etc/binfmt.d/WSLInterop.conf)" = /dev/null ]; then
            rm -f /etc/binfmt.d/WSLInterop.conf
        fi
    fi
    # The Windows GPU: nothing of Cybertron in this distribution needs it, and programs must not have it.
    # ldconfig=false keeps its libraries out of the search path of every program.
    wsl_gpu_before="$(cat /etc/wsl.conf)"
    if [ "$OPT_WSL_KEEP_GPU" -eq 0 ] && [ ! -e "$ETC_DIR/allow-wsl-gpu" ]; then
        wsl_conf_set /etc/wsl.conf automount ldconfig false
        wsl_conf_set /etc/wsl.conf gpu enabled false
    else
        wsl_conf_set /etc/wsl.conf automount ldconfig true
        wsl_conf_set /etc/wsl.conf gpu enabled true
    fi
    if [ "$wsl_gpu_before" != "$(cat /etc/wsl.conf)" ]; then WSL_GPU_CHANGED=1; fi
    if [ "$wsl_conf_before" != "$(cat /etc/wsl.conf)" ]; then
        log "updated /etc/wsl.conf (applies when the distribution restarts)"
    fi
fi
if [ ! -d /run/systemd/system ]; then
    printf '\033[1;31m[cybertron] ERROR:\033[0m systemd is not running.\n' >&2
    if [ "$IS_WSL" -eq 1 ]; then
        echo "  systemd is now enabled in /etc/wsl.conf. From Windows run:" >&2
        echo "      wsl --terminate ${WSL_DISTRO_NAME:-Ubuntu-24.04}" >&2
        echo "  then start the distro and run this script again." >&2
    else
        echo "  Cybertron needs a systemd-booted machine (not a plain container)." >&2
    fi
    exit 3
fi

log "source: $SRC_DIR  arch: $ARCH  wsl: $IS_WSL"
case "$SRC_DIR" in
    /mnt/[a-z]/*|/mnt/[a-z])
        if [ "$IS_WSL" -eq 1 ] && [ "$OPT_WSL_KEEP" -eq 0 ]; then
            warn "this copy lives on a Windows drive ($SRC_DIR), which will no longer be mounted after the distribution restarts. For later updates copy the folder into the Linux file system first (the Windows installer does this by itself)."
        fi ;;
esac
update_begin

# ---------------------------------------------------------------------------
# 1. packages
# ---------------------------------------------------------------------------
APT_OPTS=(-y -o DPkg::Lock::Timeout=600 -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold)

apt_update() {
    local try
    for try in 1 2 3; do
        if apt-get -o DPkg::Lock::Timeout=600 update; then return 0; fi
        warn "apt-get update failed (attempt $try/3); retrying"
        sleep $((try * 5))
    done
    return 1
}

apt_install() {
    local try
    for try in 1 2 3; do
        if apt-get "${APT_OPTS[@]}" install --no-install-recommends "$@"; then return 0; fi
        warn "apt-get install failed (attempt $try/3); retrying"
        sleep $((try * 5))
        apt-get -o DPkg::Lock::Timeout=600 update || true
    done
    return 1
}

# Core runtime + tools the control server and programd need.
PKGS_BASE=(
    python3 python3-aiohttp python3-venv python3-pip
    sudo curl wget ca-certificates openssh-client gnupg git jq unzip zip xz-utils less nano file
    nftables iproute2 procps psmisc util-linux locales tzdata
    dbus dbus-x11 dbus-user-session libpam-systemd
)
# One X server + VNC per program, the HTML5 viewer, and screen automation tools.
PKGS_DESKTOP=(
    tigervnc-standalone-server tigervnc-common novnc
    xauth x11-xserver-utils x11-utils x11-xkb-utils xkb-data xfonts-base
    xdotool wmctrl scrot maim imagemagick xclip xsel
    xfce4-session xfwm4 xfdesktop4 xfce4-panel xfce4-terminal xfce4-settings xfconf
    thunar mousepad xfce4-appfinder libxfce4ui-utils
    greybird-gtk-theme elementary-xfce-icon-theme adwaita-icon-theme gnome-themes-extra
    librsvg2-common librsvg2-bin libglib2.0-bin
    xdg-utils xdg-user-dirs desktop-file-utils shared-mime-info at-spi2-core
    fonts-dejavu fonts-liberation fonts-noto-color-emoji
)
# Deliberately NOT installed (they blank or lock an unattended desktop):
#   xfce4-screensaver light-locker xscreensaver xfce4-power-manager
# --no-install-recommends keeps xfce4-session from pulling them in; if a full
# desktop image already has them, program-defaults.sh disables them per program.

ensure_universe() {
    if apt-cache show xfce4-session >/dev/null 2>&1; then return 0; fi
    log "enabling the 'universe' component"
    apt_install software-properties-common
    add-apt-repository -y universe
    apt_update
}

install_chrome_amd64() {
    # Same file names and content Chrome's own package maintains, so its
    # postinst does not create a second, conflicting source entry.
    log "installing Google Chrome from the official apt repository"
    local key_tmp
    key_tmp="$(mktemp)"
    if curl -fsSL --retry 3 https://dl.google.com/linux/linux_signing_key.pub | gpg --dearmor > "$key_tmp" \
        && [ -s "$key_tmp" ]; then
        install -m 0644 "$key_tmp" /etc/apt/trusted.gpg.d/google-chrome.gpg
        rm -f "$key_tmp"
        printf '%s\n' \
            '### THIS FILE IS AUTOMATICALLY CONFIGURED ###' \
            '# You may comment out this entry, but any other modifications may be lost.' \
            'deb [arch=amd64] https://dl.google.com/linux/chrome/deb/ stable main' \
            > /etc/apt/sources.list.d/google-chrome.list
        if apt_update && apt_install google-chrome-stable; then return 0; fi
        warn "repository install failed; trying the direct .deb download"
    else
        rm -f "$key_tmp"
        warn "could not fetch Google's signing key; trying the direct .deb download"
    fi
    local deb=/tmp/google-chrome-stable_current_amd64.deb
    # (explicit returns: `set -e` is inactive inside a function called from `||`)
    curl -fL --retry 3 -o "$deb" https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb || return 1
    apt_install "$deb" || { rm -f "$deb"; return 1; }
    rm -f "$deb"
    [ -x /usr/bin/google-chrome-stable ]
}

CHROMIUM_PPA_NOTE="Chromium comes from the third-party ppa:xtradeb/apps (only chromium is taken from it; --browser none skips it)"

install_chromium_ppa() {
    # A real .deb build of Chromium (Ubuntu's own "chromium-browser" is a snap
    # shim, which does not work for per-user desktops or on WSL).
    log "installing Chromium. $CHROMIUM_PPA_NOTE"
    cat > /etc/apt/preferences.d/cybertron-xtradeb <<'PIN'
Explanation: Cybertron: take only Chromium from ppa:xtradeb/apps.
Explanation: Priority 1 = never upgrade anything else to a PPA version, but
Explanation: still allow a PPA-only dependency of chromium to be installed.
Package: *
Pin: release o=LP-PPA-xtradeb-apps
Pin-Priority: 1

Package: chromium chromium-*
Pin: release o=LP-PPA-xtradeb-apps
Pin-Priority: 700
PIN
    apt_install software-properties-common || return 1
    add-apt-repository -y -n ppa:xtradeb/apps || return 1
    apt_update || return 1
    apt_install chromium || return 1
    [ -x /usr/bin/chromium ]
}

# chromium_ppa_source -> the apt source file of ppa:xtradeb/apps, or nothing.
chromium_ppa_source() {
    local file
    for file in /etc/apt/sources.list.d/xtradeb-ubuntu-apps-*.sources /etc/apt/sources.list.d/xtradeb-ubuntu-apps-*.list; do
        if [ -f "$file" ]; then printf '%s\n' "$file"; return 0; fi
    done
    return 1
}

# Re-provisioning (every upgrade): browser security fixes. The PPA is not
# part of unattended-upgrades, so without this the programs' Chromium would stay
# at the version of the first install. Never fatal: no network, a slow mirror
# or a broken PPA only cost a warning.
upgrade_chromium_ppa() {
    local source
    source="$(chromium_ppa_source)" || return 0
    dpkg-query -W -f='${Status}' chromium 2>/dev/null | grep -q 'install ok installed' || return 0
    log "updating Chromium. $CHROMIUM_PPA_NOTE"
    if ! timeout 120 apt-get -o DPkg::Lock::Timeout=120 -o Dir::Etc::sourcelist="$source" \
            -o Dir::Etc::sourceparts=- -o APT::Get::List-Cleanup=0 update >/dev/null 2>&1; then
        warn "could not refresh ppa:xtradeb/apps (no network?); Chromium was not updated"
        return 0
    fi
    if ! timeout 600 apt-get "${APT_OPTS[@]}" install --only-upgrade --no-install-recommends chromium; then
        warn "updating Chromium failed; the installed version is kept"
    fi
    return 0
}

write_browser_policy() {
    # Quiet first run for unattended profiles; nothing here restricts browsing.
    local dir
    for dir in /etc/opt/chrome/policies/managed /etc/chromium/policies/managed; do
        install -d -m 0755 "$dir"
        cat > "$dir/cybertron.json" <<'JSON'
{
  "DefaultBrowserSettingEnabled": false,
  "MetricsReportingEnabled": false,
  "PromotionalTabsEnabled": false,
  "PrivacySandboxPromptEnabled": false,
  "BackgroundModeEnabled": false,
  "CommandLineFlagSecurityWarningsEnabled": false
}
JSON
        chmod 0644 "$dir/cybertron.json"
    done
}

BROWSER_BIN=""
detect_browser() {
    local candidate
    BROWSER_BIN=""
    for candidate in "$@"; do
        if [ -x "$candidate" ]; then BROWSER_BIN="$candidate"; return 0; fi
    done
    return 1
}

if [ "$OPT_SKIP_PACKAGES" -eq 0 ]; then
    log "installing packages (this takes a few minutes on a fresh machine)"
    apt_update || die "apt-get update failed (no network?)"
    ensure_universe
    apt_install "${PKGS_BASE[@]}" || die "installing base packages failed"
    apt_install "${PKGS_DESKTOP[@]}" || die "installing desktop packages failed"
    if [ "$OPT_NODE" -eq 1 ]; then
        apt_install nodejs npm || warn "nodejs/npm could not be installed"
    fi

    kind="$OPT_BROWSER"
    if [ "$kind" = auto ]; then
        if [ "$ARCH" = amd64 ]; then kind=chrome; else kind=chromium; fi
    fi
    if [ "$kind" = chrome ] && [ "$ARCH" != amd64 ]; then
        warn "Google Chrome has no Linux arm64 build; installing Chromium instead"
        kind=chromium
    fi
    case "$kind" in
        chrome)
            detect_browser /usr/bin/google-chrome-stable || install_chrome_amd64 \
                || warn "Google Chrome installation failed" ;;
        chromium)
            if detect_browser /usr/bin/chromium; then
                upgrade_chromium_ppa
            else
                install_chromium_ppa || warn "Chromium installation failed"
            fi ;;
        none) log "skipping browser installation (--browser none)" ;;
    esac
    write_browser_policy

    if command -v locale-gen >/dev/null 2>&1 && ! locale -a 2>/dev/null | grep -qi '^en_US\.utf-\?8$'; then
        locale-gen en_US.UTF-8 >/dev/null 2>&1 || true
    fi
else
    log "skipping packages (--skip-packages)"
fi

for required in python3 Xtigervnc startxfce4 dbus-run-session xauth mcookie nft visudo runuser xdotool wmctrl; do
    command -v "$required" >/dev/null 2>&1 || die "required command '$required' is missing (run without --skip-packages)"
done
python3 -c 'import aiohttp' 2>/dev/null || die "python3-aiohttp is missing (run without --skip-packages)"
[ -f /usr/share/novnc/core/rfb.js ] || die "noVNC is missing (/usr/share/novnc/core/rfb.js)"

# ---------------------------------------------------------------------------
# 2. users, groups, directories
# ---------------------------------------------------------------------------
log "creating users and directories"
getent group cybertron-programs >/dev/null || groupadd --system cybertron-programs
getent group cybertron >/dev/null || groupadd --system cybertron
if ! id -u cybertron >/dev/null 2>&1; then
    useradd --system --gid cybertron --home-dir "$DATA_DIR" --no-create-home \
        --shell /usr/sbin/nologin --comment "Cybertron control server" cybertron
fi

install -d -m 0755 -o root -g root "$ETC_DIR" "$ETC_DIR/programs"
# >>> data_folders
install -d -m 0750 -o cybertron -g cybertron "$DATA_DIR"
# The server can put a link in the place of everything below this folder, and root would
# give it whatever that points to. So these are made with the server's own rights.
runuser -u cybertron -- install -d -m 0750 "$DATA_DIR/brain" "$DATA_DIR/brain/shared" "$DATA_DIR/programs" \
    || warn "the folders for the data could not be prepared; the output of this installation says why. They must belong to the user cybertron."
# <<< data_folders

# --- who may reach the UI ------------------------------------------------------
# CYBERTRON_AUTH=none (default): no login. The port is the access control:
#   WSL       bind 127.0.0.1 (Windows reaches it through localhost forwarding)
#   other VM  bind 0.0.0.0 + CYBERTRON_ALLOW_FROM, enforced by `gridctl
#             firewall-sync` (nft table inet cybertron, chain input) and again by
#             the server itself.
# >>> ui_access_env
GRIDCTL_SRC="$SRC_DIR/vm/gridctl"

# >>> allow_from_helpers
# check_allow_from LIST -> the normalised list on stdout; dies on an invalid entry.
check_allow_from() {
    local out
    if ! out="$(DRY_RUN=1 python3 "$GRIDCTL_SRC" allow-from-check "$1" 2>/dev/null)"; then
        die "invalid address list '$1': $(printf '%s' "$out" | sed -n 's/.*"error": *"\(.*\)"}.*/\1/p')"
    fi
    printf '%s' "$out" | sed -n 's/.*"allow_from": *"\([^"]*\)".*/\1/p'
}

# ssh_client_ip -> address of the SSH client this script is run from, or nothing.
# sudo's env_reset drops SSH_CONNECTION / SSH_CLIENT, so when they are not in our
# own environment they are read from the environment of the parent processes
# (sudo itself, the login shell: root may read /proc/<pid>/environ).
ssh_client_ip() {
    local conn="${SSH_CONNECTION:-${SSH_CLIENT:-}}" pid="$$" hops=0 ip proc="${CYBERTRON_PROC:-/proc}"
    while [ -z "$conn" ] && [ "$hops" -lt 16 ]; do
        pid="$(awk '/^PPid:/ { print $2 }' "$proc/$pid/status" 2>/dev/null || true)"
        case "$pid" in ""|0|1|*[!0-9]*) break ;; esac
        conn="$(tr '\0' '\n' 2>/dev/null < "$proc/$pid/environ" | sed -n -e 's/^SSH_CONNECTION=//p' -e 's/^SSH_CLIENT=//p' | head -n 1 || true)"
        hops=$((hops + 1))
    done
    ip="${conn%% *}"
    ip="${ip%%\%*}"                       # fe80::1%eth0 -> fe80::1
    case "$ip" in ::ffff:*.*) ip="${ip#::ffff:}" ;; esac
    case "$ip" in ""|127.*|::1) return 0 ;; esac
    [[ "$ip" =~ ^[0-9A-Fa-f:.]{2,45}$ ]] || return 0
    printf '%s' "$ip"
}

# private_subnets -> the directly connected RFC1918 IPv4 subnets, comma separated
# (not the bridges of local containers / nested VMs).
private_subnets() {
    ip -4 route show scope link 2>/dev/null | awk '
        {
            dev = ""
            for (i = 2; i < NF; i++) if ($i == "dev") dev = $(i + 1)
            if (dev ~ /^(lo$|docker|br-|veth|virbr|lxc|lxd|cni|podman|tailscale|wg)/) next
            if ($1 !~ /^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+\/[0-9]+$/) next
            split($1, o, /[.\/]/)
            if (o[1] == 10 || (o[1] == 172 && o[2] >= 16 && o[2] <= 31) || (o[1] == 192 && o[2] == 168)) {
                if (!seen[$1]++) list = list (list == "" ? "" : ",") $1
            }
        }
        END { print list }'
}

# default_allow_from -> what CYBERTRON_ALLOW_FROM gets when nothing was configured.
default_allow_from() {
    local ip
    if [ -n "${OPT_ALLOW_HINT:-}" ]; then printf '%s' "$OPT_ALLOW_HINT"; return 0; fi
    ip="$(ssh_client_ip)"
    if [ -n "$ip" ]; then printf '%s' "$ip"; else private_subnets; fi
}
# <<< allow_from_helpers

env_get() { sed -n "s/^$1=//p" "$ENV_FILE" 2>/dev/null | tail -n 1 | tr -d "\"'" ; }
set_env() {
    if grep -q "^$1=" "$ENV_FILE"; then
        sed -i "s|^$1=.*|$1=$2|" "$ENV_FILE"
    else
        printf '%s=%s\n' "$1" "$2" >> "$ENV_FILE"
    fi
}
is_loopback_addr() { case "$1" in 127.*|::1|localhost) return 0 ;; *) return 1 ;; esac; }

DEFAULT_BIND=0.0.0.0
[ "$IS_WSL" -eq 1 ] && DEFAULT_BIND=127.0.0.1
if [ "$OPT_ALLOW_FROM_SET" -eq 1 ]; then
    OPT_ALLOW_FROM="$(check_allow_from "$OPT_ALLOW_FROM")"
fi

AUTH_SWITCHED_OFF=0
if [ ! -f "$ENV_FILE" ]; then
    NEW_AUTH="${OPT_AUTH:-none}"
    NEW_BIND="${OPT_BIND:-$DEFAULT_BIND}"
    cat > "$ENV_FILE" <<ENV
# Cybertron control server settings (read by cybertron.service and gridctl).
CYBERTRON_BIND=${NEW_BIND}
CYBERTRON_PORT=${OPT_PORT:-7717}
CYBERTRON_DATA=${DATA_DIR}
# Extra host names the UI may be opened under (comma separated). IP addresses,
# localhost and this machine's own host name are always accepted.
#CYBERTRON_ALLOWED_HOSTS=
# Login. none = no login: the UI opens straight into the grid, and whoever can
# reach its port has full control of the programs (see CYBERTRON_ALLOW_FROM).
# password = admin password, chosen on first use with the setup token; set it
# with "sudo bash /opt/cybertron/vm/provision.sh --auth password".
CYBERTRON_AUTH=${NEW_AUTH}
ENV
else
    [ -n "$OPT_BIND" ] && set_env CYBERTRON_BIND "$OPT_BIND"
    [ -n "$OPT_PORT" ] && set_env CYBERTRON_PORT "$OPT_PORT"
    grep -q '^CYBERTRON_DATA=' "$ENV_FILE" || set_env CYBERTRON_DATA "$DATA_DIR"
    grep -q '^CYBERTRON_PORT=' "$ENV_FILE" || set_env CYBERTRON_PORT 7717
    if ! grep -q 'CYBERTRON_ALLOWED_HOSTS' "$ENV_FILE"; then
        printf '%s\n' \
            '# Extra host names the UI may be opened under (comma separated). IP addresses,' \
            "# localhost and this machine's own host name are always accepted." \
            '#CYBERTRON_ALLOWED_HOSTS=' >> "$ENV_FILE"
    fi
    if ! grep -q '^CYBERTRON_AUTH=' "$ENV_FILE"; then
        # Upgrade from a version that always had the admin login: it is off by
        # default now (--auth password keeps it).
        printf '%s\n' \
            '# Login. none = no login: whoever can reach the UI port has full control of the' \
            '# programs (see CYBERTRON_ALLOW_FROM). password = admin password (provision.sh --auth password).' \
            "CYBERTRON_AUTH=${OPT_AUTH:-none}" >> "$ENV_FILE"
        if [ "${OPT_AUTH:-none}" = none ]; then
            AUTH_SWITCHED_OFF=1
            # The old default was 0.0.0.0 behind a password. Without one, WSL
            # only listens on loopback.
            if [ "$IS_WSL" -eq 1 ] && [ -z "$OPT_BIND" ]; then set_env CYBERTRON_BIND 127.0.0.1; fi
        fi
    elif [ -n "$OPT_AUTH" ]; then
        set_env CYBERTRON_AUTH "$OPT_AUTH"
    fi
    grep -q '^CYBERTRON_BIND=' "$ENV_FILE" || set_env CYBERTRON_BIND "$DEFAULT_BIND"
fi
AUTH_MODE="$(env_get CYBERTRON_AUTH)"
case "$AUTH_MODE" in
    none|password) ;;
    *) die "CYBERTRON_AUTH in $ENV_FILE must be none or password (found '$AUTH_MODE')" ;;
esac
BIND_ADDR="$(env_get CYBERTRON_BIND)"

if [ "$AUTH_MODE" = password ]; then
    if ! grep -q 'CYBERTRON_SESSION_KEY' "$ENV_FILE"; then
        # Password mode: sessions are bound to a session key. A commented-out
        # line is an operator's choice and is left alone.
        printf '%s\n' \
            '# Password mode: every session needs its session key in addition to the cookie (see README).' \
            'CYBERTRON_SESSION_KEY=required' >> "$ENV_FILE"
    fi
else
    # No login, no sessions: the line written by earlier versions means nothing
    # now. It is removed (not just ignored) so the file says what is in force.
    sed -i \
        -e '/^CYBERTRON_SESSION_KEY=/d' \
        -e '/^# Every session needs its session key/d' \
        -e '/^# origin-scoped storage) in addition to the cookie/d' \
        -e '/^# web servers a program starts on other ports\. Remove only/d' \
        -e '/^# cannot send the X-Cybertron-Key header\.$/d' \
        -e '/^# Password mode: every session needs its session key/d' "$ENV_FILE"
fi

# CYBERTRON_ALLOW_FROM: --allow-from always wins; an existing line (even an empty
# one) is never touched otherwise; a default is only computed where it matters
# (no login, not bound to loopback).
if [ "$OPT_ALLOW_FROM_SET" -eq 1 ]; then
    grep -q '^CYBERTRON_ALLOW_FROM=' "$ENV_FILE" || printf '%s\n' \
        '# Addresses (IPs / CIDRs, comma separated) that may reach the UI besides this machine.' >> "$ENV_FILE"
    set_env CYBERTRON_ALLOW_FROM "$OPT_ALLOW_FROM"
elif ! grep -q '^CYBERTRON_ALLOW_FROM=' "$ENV_FILE"; then
    if [ "$AUTH_MODE" = none ] && ! is_loopback_addr "$BIND_ADDR"; then
        ALLOW_DEFAULT="$(check_allow_from "$(default_allow_from)")"
        printf '%s\n' \
            '# Addresses (IPs / CIDRs, comma separated) that may reach the UI besides this machine.' \
            '# There is no login: everything listed here has full control of the programs. Enforced by' \
            '# the firewall (gridctl firewall-sync) and by the server. After editing run:' \
            '#   sudo /opt/cybertron/vm/gridctl firewall-sync && sudo systemctl restart cybertron' \
            "CYBERTRON_ALLOW_FROM=${ALLOW_DEFAULT}" >> "$ENV_FILE"
        if [ -z "$ALLOW_DEFAULT" ]; then
            warn "no SSH client and no private subnet found: the UI is reachable from this machine only. Re-run with --allow-from <address of your PC>."
        fi
    elif ! grep -q 'CYBERTRON_ALLOW_FROM=' "$ENV_FILE"; then
        printf '%s\n' \
            '# Addresses (IPs / CIDRs, comma separated) that may reach the UI besides this machine,' \
            '# when the server is not bound to loopback. Not set: no restriction (password mode),' \
            '# or irrelevant (bound to loopback).' \
            '#CYBERTRON_ALLOW_FROM=' >> "$ENV_FILE"
    fi
fi

# CYBERTRON_WEB_UPDATES: only ever set by --web-updates. Without the line they are off
# (gridctl update-policy).
if [ -n "${OPT_WEB_UPDATES:-}" ]; then
    grep -q '^CYBERTRON_WEB_UPDATES=' "$ENV_FILE" || printf '%s\n' \
        '# Upgrades from the web. on = whoever can use the UI may install a newer signed release' \
        '# of Cybertron; off, or no such line = nobody may (provision.sh --web-updates on|off).' >> "$ENV_FILE"
    set_env CYBERTRON_WEB_UPDATES "$OPT_WEB_UPDATES"
fi
# <<< ui_access_env
# What was asked for here counts, so the word of the switch in Settings goes.
[ -z "${OPT_WEB_UPDATES:-}" ] || rm -f "$ETC_DIR/web-updates"
chown root:root "$ENV_FILE"; chmod 0644 "$ENV_FILE"
PORT="$(sed -n 's/^CYBERTRON_PORT=\([0-9][0-9]*\)$/\1/p' "$ENV_FILE" | head -n 1)"
PORT="${PORT:-7717}"

# The setup token only exists where there is a password to set.
if [ "$AUTH_MODE" = password ]; then
    if [ ! -s "$ETC_DIR/setup-token" ]; then
        ( umask 077; head -c 18 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=\n' > "$ETC_DIR/setup-token.new"; echo >> "$ETC_DIR/setup-token.new" )
        mv -f "$ETC_DIR/setup-token.new" "$ETC_DIR/setup-token"
    fi
    chown root:cybertron "$ETC_DIR/setup-token"; chmod 0640 "$ETC_DIR/setup-token"
fi

# Browser choice for programd (single line: absolute path).
if detect_browser /usr/bin/google-chrome-stable /usr/bin/chromium /usr/bin/chromium-browser; then
    case "$OPT_BROWSER" in
        chromium) detect_browser /usr/bin/chromium /usr/bin/chromium-browser /usr/bin/google-chrome-stable || true ;;
    esac
    printf '%s\n' "$BROWSER_BIN" > "$ETC_DIR/browser"
    chmod 0644 "$ETC_DIR/browser"
    log "browser: $BROWSER_BIN"
elif [ ! -s "$ETC_DIR/browser" ]; then
    warn "no browser installed; browser tools will not work until one is (re-run without --browser none)"
fi

# Ubuntu 24.04 (kernel.apparmor_restrict_unprivileged_userns=1) only lets
# programs with an AppArmor profile that grants `userns` build a user-namespace
# sandbox. Google Chrome ships such a profile (/etc/apparmor.d/chrome); the
# Chromium .deb from the PPA does not, has no setuid helper either, and would
# be left with no sandbox at all. Same form as the stock chrome profile.
# Runs on every provisioning (existing installations get it too); nothing to do
# where AppArmor or the restriction is absent (WSL kernels, containers).
install_chromium_apparmor() {
    local elf="" candidate profile=/etc/apparmor.d/cybertron-chromium other
    [ -d /sys/kernel/security/apparmor ] || return 0
    [ -e /proc/sys/kernel/apparmor_restrict_unprivileged_userns ] || return 0
    # the profile must name the real ELF: /usr/bin/chromium is a shell wrapper
    for candidate in /usr/lib/chromium/chromium /usr/lib/chromium-browser/chromium-browser /usr/lib/chromium-browser/chrome; do
        if [ -f "$candidate" ] && [ -x "$candidate" ]; then elf="$candidate"; break; fi
    done
    if [ -z "$elf" ]; then
        rm -f "$profile"
        return 0
    fi
    if ! command -v apparmor_parser >/dev/null 2>&1; then
        warn "apparmor_parser is missing (apt install apparmor): the Chromium sandbox cannot be enabled"
        return 0
    fi
    # two profiles attached to one binary break its exec: defer to a distro/PPA one
    other="$(find /etc/apparmor.d -maxdepth 1 -type f ! -name cybertron-chromium \
        -exec grep -lE "(^|[[:space:]])${elf}[[:space:]]+(flags=[^{]*)?\{" {} + 2>/dev/null | head -n 1 || true)"
    if [ -n "$other" ]; then
        log "AppArmor: $elf is already covered by $other"
        rm -f "$profile"
        return 0
    fi
    cat > "$profile.cybertron-new" <<PROFILE
# Cybertron: lets the sandbox of the programs' Chromium create user namespaces
# (kernel.apparmor_restrict_unprivileged_userns=1). Like the stock "chrome"
# profile this allows everything and only gives the binary a name.
# Written by /opt/cybertron/vm/provision.sh; local additions: local/cybertron-chromium

abi <abi/4.0>,
include <tunables/global>

profile cybertron-chromium ${elf} flags=(unconfined) {
  userns,

  # Site-specific additions and overrides. See local/README for details.
  include if exists <local/cybertron-chromium>
}
PROFILE
    mv -f "$profile.cybertron-new" "$profile"
    chmod 0644 "$profile"
    if apparmor_parser -r "$profile" >/dev/null 2>&1; then
        log "AppArmor: profile cybertron-chromium loaded (browser sandbox for $elf)"
    else
        warn "AppArmor refused $profile (apparmor_parser -r $profile shows why); the Chromium sandbox may not start"
        rm -f "$profile"
    fi
}
install_chromium_apparmor

# Sandbox opt-out for programd and the desktop launcher. Sticky on purpose (the
# Windows installer never passes the flag): remove the file to take it back.
if [ "$OPT_ALLOW_NO_SANDBOX" -eq 1 ]; then
    : > "$ETC_DIR/allow-no-sandbox"
    chown root:root "$ETC_DIR/allow-no-sandbox"; chmod 0644 "$ETC_DIR/allow-no-sandbox"
fi
if [ -e "$ETC_DIR/allow-no-sandbox" ]; then
    warn "browser sandbox opt-out is ACTIVE ($ETC_DIR/allow-no-sandbox): programs may run their browser with --no-sandbox. Undo: rm $ETC_DIR/allow-no-sandbox"
fi

# >>> browser_sandbox_selftest
# Does the browser sandbox really start for an unprivileged account?
browser_sandbox_selftest() {
    local browser="$1" dir errors rc=0
    command -v runuser >/dev/null 2>&1 && command -v timeout >/dev/null 2>&1 || return 0
    # a file of root, outside the folder: in there the account could make it a link, and
    # root would write to and read from whatever that points to
    errors="$(mktemp /tmp/cybertron-sandbox-errors.XXXXXX)" || return 0
    dir="$(mktemp -d /tmp/cybertron-sandbox-test.XXXXXX)" || { rm -f "$errors"; return 0; }
    chown cybertron:cybertron "$dir"
    runuser -u cybertron -- env -i HOME="$dir" PATH=/usr/bin:/bin timeout 60 "$browser" \
        --headless --disable-gpu --no-first-run --user-data-dir="$dir/profile" \
        --dump-dom about:blank >/dev/null 2>"$errors" || rc=$?
    if [ "$rc" -eq 0 ]; then
        log "browser sandbox: ok"
    elif grep -qiE 'sandbox|namespace' "$errors" 2>/dev/null; then
        warn "the browser sandbox does NOT start on this machine. Programs cannot use the browser until this is fixed (dmesg | grep -i apparmor); as a last resort re-run with --allow-no-sandbox."
    else
        warn "the browser self-test failed (exit $rc): $(tail -n 2 "$errors" 2>/dev/null | tr '\n' ' ')"
    fi
    rm -rf "$dir" "$errors"
}
# <<< browser_sandbox_selftest
if [ -s "$ETC_DIR/browser" ] && [ -x "$(head -n 1 "$ETC_DIR/browser")" ]; then
    browser_sandbox_selftest "$(head -n 1 "$ETC_DIR/browser")"
fi

# WSL: operator override for the host-access gate in `gridctl session-prep`.
if [ "$IS_WSL" -eq 1 ] && [ "$OPT_WSL_KEEP" -eq 1 ]; then
    : > "$ETC_DIR/allow-wsl-host-access"
    chmod 0644 "$ETC_DIR/allow-wsl-host-access"
else
    rm -f "$ETC_DIR/allow-wsl-host-access"
fi
# Sticky, like allow-no-sandbox: the Windows installer does not know this option.
if [ "$IS_WSL" -eq 1 ] && [ "$OPT_WSL_KEEP_GPU" -eq 1 ]; then
    : > "$ETC_DIR/allow-wsl-gpu"
    chmod 0644 "$ETC_DIR/allow-wsl-gpu"
fi

# ---------------------------------------------------------------------------
# 3. code -> /opt/cybertron
# ---------------------------------------------------------------------------
if [ "$SRC_DIR" != "$INSTALL_DIR" ]; then
    log "installing code to $INSTALL_DIR"
    staging="${INSTALL_DIR}.new.$$"
    rm -rf "$staging"
    install -d -m 0755 "$staging"
    # from a git checkout only what git does not ignore: programs can read all of this
    bash "$SRC_DIR/vm/source-files.sh" "$SRC_DIR" | TAR_OPTIONS=--no-unquote tar -C "$SRC_DIR" \
        --exclude=./.git --exclude=./.venv --exclude=./.pytest_cache --exclude=./node_modules \
        --exclude='__pycache__' --exclude='*.pyc' --exclude='.DS_Store' \
        --exclude='.env' --exclude='.env.*' --exclude='*.db' --exclude='*.db-wal' --exclude='*.db-shm' \
        --exclude='*.log' \
        --null -T - -cf - | tar -C "$staging" --no-same-owner --no-same-permissions -xf -
    # (the modes of a shared folder can let everybody write, and the chmod below comes too late for that)
    [ -f "$staging/vm/gridctl" ] || die "copy to $staging is incomplete"
    version_record_write "$staging"
    old="${INSTALL_DIR}.old.$$"
    if [ -e "$INSTALL_DIR" ]; then mv "$INSTALL_DIR" "$old"; fi
    mv "$staging" "$INSTALL_DIR"
    rm -rf "$old"
fi

# Checkouts that passed through Windows may carry CRLF line endings.
find "$INSTALL_DIR" -type f \
    \( -name '*.sh' -o -name '*.py' -o -name 'gridctl' -o -name 'cybertron-update' -o -name 'cybertron-snapshot' -o -name '*.service' \
       -o -name '*.timer' -o -name '*.nft' -o -name '*.svg' \) \
    -exec sed -i 's/\r$//' {} +

chown -R root:root "$INSTALL_DIR"
chmod -R u+rwX,go+rX,go-w "$INSTALL_DIR"
chmod 0755 "$INSTALL_DIR/vm/gridctl" "$INSTALL_DIR/vm/cybertron-update" "$INSTALL_DIR/vm/cybertron-snapshot" "$INSTALL_DIR/vm/provision.sh" "$INSTALL_DIR"/vm/session/*.sh
find "$INSTALL_DIR/scripts" -maxdepth 1 -type f \( -name '*.sh' -o -name '*.py' \) -exec chmod 0755 {} + 2>/dev/null || true

# Services cannot write __pycache__ into a root-owned tree: precompile once.
for pkg_dir in common server programd; do
    if [ -d "$INSTALL_DIR/$pkg_dir" ]; then
        python3 -m compileall -q "$INSTALL_DIR/$pkg_dir" >/dev/null 2>&1 || warn "byte-compiling $pkg_dir failed"
    fi
done

# Wallpaper: render the SVG once (the SVG itself is the fallback).
if command -v rsvg-convert >/dev/null 2>&1 && [ -f "$INSTALL_DIR/vm/assets/wallpaper.svg" ]; then
    rsvg-convert -w 1920 -h 1200 -o "$INSTALL_DIR/vm/assets/wallpaper.png" "$INSTALL_DIR/vm/assets/wallpaper.svg" \
        && chmod 0644 "$INSTALL_DIR/vm/assets/wallpaper.png" \
        || warn "could not render wallpaper.png (the SVG will be used)"
fi

# ---------------------------------------------------------------------------
# 4. sudoers, tmpfiles, systemd units
# ---------------------------------------------------------------------------
log "installing sudoers rule, tmpfiles entry and systemd units"
sudoers_tmp="$(mktemp)"
cat > "$sudoers_tmp" <<'SUDOERS'
# Cybertron: the control server may run the root helper, and nothing else.
Defaults:cybertron !requiretty, !lecture, env_reset
cybertron ALL=(root) NOPASSWD: /opt/cybertron/vm/gridctl
SUDOERS
visudo -cf "$sudoers_tmp" >/dev/null || { rm -f "$sudoers_tmp"; die "generated sudoers rule failed validation"; }
install -m 0440 -o root -g root "$sudoers_tmp" /etc/sudoers.d/cybertron
rm -f "$sudoers_tmp"
visudo -c >/dev/null || { rm -f /etc/sudoers.d/cybertron; die "sudoers validation failed after install; rule removed"; }

cat > /etc/tmpfiles.d/cybertron.conf <<'TMPFILES'
# Cybertron runtime directory; per-program subdirectories are created by
# `gridctl session-prep` when a desktop starts.
d /run/cybertron 0755 root root -
d /run/cybertron-hostgpu 0750 root cybertron -
# Private /tmp of every program (<dir>/<slug>, bind-mounted over /tmp in its
# units). "D": emptied at boot like /tmp; gridctl recreates the subdirectories.
D /var/lib/cybertron-tmp 0700 root root -
# The same for the small /dev of every program (see `gridctl devices-check`).
D /var/lib/cybertron-dev 0711 root root -
TMPFILES
systemd-tmpfiles --create /etc/tmpfiles.d/cybertron.conf

# polkit never authorises anything for a program account. This closes, among
# others, `loginctl enable-linger` (a user manager that outlives the desktop),
# reboot/power-off and PackageKit actions. Programs with "allow sudo" use sudo.
if [ -d /etc/polkit-1/rules.d ]; then
    cat > /etc/polkit-1/rules.d/49-cybertron.rules <<'POLKIT'
// Cybertron: program accounts (group cybertron-programs) get nothing through polkit.
polkit.addRule(function(action, subject) {
    if (subject.isInGroup("cybertron-programs")) {
        return polkit.Result.NO;
    }
});
POLKIT
    chown root:root /etc/polkit-1/rules.d/49-cybertron.rules
    chmod 0644 /etc/polkit-1/rules.d/49-cybertron.rules
fi

# Before the server and the programs start.
ssh_rule

# A restarted systemd-resolved has a fresh API socket: close it again for
# INTERNET=off programs right away ("+" = as root, "-" = never fail the resolver).
install -d -m 0755 /etc/systemd/system/systemd-resolved.service.d
cat > /etc/systemd/system/systemd-resolved.service.d/cybertron.conf <<'DROPIN'
[Service]
ExecStartPost=+-/opt/cybertron/vm/gridctl resolver-sync
DROPIN
chmod 0644 /etc/systemd/system/systemd-resolved.service.d/cybertron.conf

# Sandbox settings of a unit apply when it starts: remember whether running
# desktops would need a restart to get this version's settings.
PROGRAM_UNITS_CHANGED=0
for unit in 'cybertron-desktop@.service' 'cybertron-programd@.service'; do
    if [ -f "/etc/systemd/system/$unit" ] && ! cmp -s "$INSTALL_DIR/vm/systemd/$unit" "/etc/systemd/system/$unit"; then
        PROGRAM_UNITS_CHANGED=1
    fi
done
for unit in cybertron.service cybertron-firewall.service cybertron-firewall-check.service \
    cybertron-firewall-check.timer 'cybertron-desktop@.service' 'cybertron-programd@.service'; do
    install -m 0644 -o root -g root "$INSTALL_DIR/vm/systemd/$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload

# Programs get no GPU and no other device. Whether that works here is tried in a unit of its own, before
# a program starts with it; what does not work is left out, and the report at the end says so.
"$INSTALL_DIR/vm/gridctl" devices-check >/dev/null || warn "could not check whether devices are closed for programs"

# The VM must never suspend under the programs (desktop images auto-suspend when idle).
if [ "$IS_WSL" -eq 0 ]; then
    systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target >/dev/null 2>&1 || true
fi

# Host firewall, if the admin enabled one. This only keeps ufw out of the way:
# who may actually connect is decided by our own nft table (CYBERTRON_ALLOW_FROM).
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q '^Status: active'; then
    ufw allow "${PORT}/tcp" comment 'Cybertron UI' >/dev/null 2>&1 || warn "could not open port $PORT in ufw"
fi

systemctl enable cybertron-firewall.service cybertron.service >/dev/null 2>&1 \
    || die "could not enable the Cybertron services"

# Before v0.2.0 the lock of gridctl had this name. A command of such a version that is
# still at work ends first, so that the rules loaded below are the last word.
if [ -e "$ETC_DIR/.gridctl.lock" ]; then
    flock -w 30 "$ETC_DIR/.gridctl.lock" true || true
    rm -f "$ETC_DIR/.gridctl.lock"
fi

# Loads the nft table and every other per-program isolation rule. Desktops only
# Wants= this unit, so restarting it does not touch running programs; but they fail
# closed: `gridctl session-prep` refuses to start a desktop without its rules.
if ! systemctl restart cybertron-firewall.service; then
    warn "the firewall rules could not be loaded (journalctl -u cybertron-firewall -n 30). Program desktops will REFUSE TO START until this is fixed, and programs that are running now are not isolated from each other's browser ports."
fi
systemctl enable --now cybertron-firewall-check.timer >/dev/null 2>&1 \
    || warn "could not enable cybertron-firewall-check.timer (the firewall watchdog)"

WSL_EXPOSURE=""
if [ "$IS_WSL" -eq 1 ] && [ "$OPT_WSL_KEEP" -eq 0 ]; then
    # wsl.conf alone does not remove the interop handler on every WSL version
    # (WSL 3 keeps it registered): switch it off in the kernel right now.
    "$INSTALL_DIR/vm/gridctl" wsl-lockdown >/dev/null 2>&1 || true
    WSL_EXPOSURE="$(wsl_host_exposure)"
fi

# Everything is in place. Before the server starts: see manual_end in cybertron-update.
update_end

# Desktop defaults of existing programs are refreshed lazily (program-defaults.sh runs
# at every desktop start). Code is not: a running programd keeps the old modules in
# memory, so the tool daemons are restarted on every provisioning. try-restart
# only touches running ones; KillMode=process keeps the browser and background
# jobs, and programd re-attaches. Done before the server restart, so the new server
# finds new daemons.
if [ "$OPT_NO_START" -eq 0 ]; then
    if [ "$OPT_RESTART_PROGRAMS" -eq 0 ]; then
        log "restarting the tool daemons of running programs (desktops and browsers keep running)"
        systemctl try-restart 'cybertron-programd@*.service' \
            || warn "not every tool daemon restarted cleanly (systemctl list-units 'cybertron-programd@*')"
    fi
    log "starting the control server"
    systemctl restart cybertron.service || warn "cybertron.service failed to start (journalctl -u cybertron -n 50)"
    if [ "$OPT_RESTART_PROGRAMS" -eq 1 ]; then
        for conf in "$ETC_DIR"/programs/*.conf; do
            [ -f "$conf" ] || continue
            slug="$(basename "$conf" .conf)"
            log "restarting desktop of program $slug"
            "$INSTALL_DIR/vm/gridctl" desktop-restart "$slug" >/dev/null || warn "could not restart program $slug"
        done
    elif [ "$PROGRAM_UNITS_CHANGED" -eq 1 ]; then
        running=""
        for conf in "$ETC_DIR"/programs/*.conf; do
            [ -f "$conf" ] || continue
            slug="$(basename "$conf" .conf)"
            if systemctl is-active --quiet "cybertron-desktop@${slug}.service"; then running="$running $slug"; fi
        done
        if [ -n "$running" ]; then
            warn "this update changes the sandbox of the program desktops. Desktops that are running now keep the OLD settings until they are restarted (this closes their browsers):$running. Restart them from the UI, with 'gridctl desktop-restart <slug>', or re-run with --restart-programs."
        fi
    fi
else
    warn "--no-start: nothing was restarted. Running programs keep the OLD code until 'systemctl try-restart \"cybertron-programd@*\"' (or a desktop restart), the server until 'systemctl restart cybertron'."
fi

# ---------------------------------------------------------------------------
# 5. report
# ---------------------------------------------------------------------------
auth_json=""
if [ "$OPT_NO_START" -eq 0 ]; then
    for _ in $(seq 1 40); do
        auth_json="$(curl -fsS --max-time 2 "http://127.0.0.1:${PORT}/api/auth" 2>/dev/null || true)"
        [ -n "$auth_json" ] && break
        sleep 0.5
    done
fi

echo
echo "=============================================================="
echo " CYBERTRON is installed"
echo "=============================================================="
ACCESS_JSON="$("$INSTALL_DIR/vm/gridctl" access 2>/dev/null || true)"
ACCESS_SUMMARY="$(printf '%s' "$ACCESS_JSON" | sed -n 's/.*"summary": *"\([^"]*\)".*/\1/p')"
if [ "$IS_WSL" -eq 1 ] || is_loopback_addr "$BIND_ADDR"; then
    echo "  URL:          http://localhost:${PORT}/"
fi
if ! is_loopback_addr "$BIND_ADDR"; then
    for ip in $(hostname -I 2>/dev/null); do
        case "$ip" in
            *:*) ;;
            *) echo "  URL:          http://${ip}:${PORT}/" ;;
        esac
    done
fi
if [ "$OPT_NO_START" -eq 1 ]; then
    echo "  Server:       not started (--no-start); systemctl start cybertron"
elif [ -z "$auth_json" ]; then
    echo "  Server:       NOT RESPONDING yet - check: journalctl -u cybertron -n 50"
fi
if [ "$AUTH_MODE" = none ]; then
    echo "  Login:        none - the UI opens straight into the grid (CYBERTRON_AUTH=none)"
    echo "  UI reachable from: ${ACCESS_SUMMARY:-unknown (run: sudo $INSTALL_DIR/vm/gridctl access)}"
    echo "                Anything that can connect from there has full control of the programs."
    if ! is_loopback_addr "$BIND_ADDR"; then
        echo "                Change it: sudo bash $INSTALL_DIR/vm/provision.sh --skip-packages --allow-from <ip[,ip/cidr...]>"
    fi
    echo "                Want a password instead: sudo bash $INSTALL_DIR/vm/provision.sh --skip-packages --auth password"
    if [ "$AUTH_SWITCHED_OFF" -eq 1 ]; then
        echo "                (This update removed the admin login; the old password is no longer asked for.)"
    fi
else
    echo "  Login:        admin password (CYBERTRON_AUTH=password)"
    echo "  UI reachable from: ${ACCESS_SUMMARY:-unknown}"
    if printf '%s' "$auth_json" | grep -q '"setup_required"[[:space:]]*:[[:space:]]*false'; then
        echo "  Admin:        password already set (log in with it)"
    else
        echo "  Setup token:  $(cat "$ETC_DIR/setup-token")"
        echo "                (asked once, to set the admin password; also in $ETC_DIR/setup-token)"
    fi
fi
if [ -s "$ETC_DIR/browser" ]; then
    echo "  Program browser:  $(cat "$ETC_DIR/browser")"
fi
if "$INSTALL_DIR/vm/gridctl" update-policy 2>/dev/null | grep -q '"allowed": true'; then
    echo "  Web upgrades: on - whoever can use the UI may install a newer signed release"
    echo "                Turn them off in Settings > Updates, or: sudo $INSTALL_DIR/vm/gridctl update-web off"
fi
DEVICES_JSON="$("$INSTALL_DIR/vm/gridctl" devices 2>/dev/null || true)"
DEVICES_SUMMARY="$(printf '%s' "$DEVICES_JSON" | sed -n 's/.*"summary": *"\([^"]*\)".*/\1/p')"
echo "  GPU and devices:  ${DEVICES_SUMMARY:-unknown (run: sudo $INSTALL_DIR/vm/gridctl devices)}"
if [ "$WSL_GPU_CHANGED" -eq 1 ]; then
    echo
    echo "  RESTART NEEDED for the GPU setting in /etc/wsl.conf. From Windows (PowerShell):"
    echo "      wsl --terminate ${WSL_DISTRO_NAME:-<distro>}      (or: wsl --shutdown)"
    echo "  then start Cybertron again. Until then the line above is what keeps programs from the GPU."
fi
if [ -n "$WSL_EXPOSURE" ]; then
    echo
    echo "  RESTART REQUIRED: ${WSL_EXPOSURE}."
    echo "  /etc/wsl.conf now switches this off, which applies when the distribution"
    echo "  restarts. From Windows (PowerShell):"
    echo "      wsl --terminate ${WSL_DISTRO_NAME:-<distro>}      (or: wsl --shutdown)"
    echo "  then start Cybertron again. Program desktops refuse to start until then."
fi
echo "  Logs:         journalctl -u cybertron -f"
echo "=============================================================="
