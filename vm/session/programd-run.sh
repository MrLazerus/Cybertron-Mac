#!/bin/bash
# Wrapper for cybertron-programd@<slug>.service: waits for the program's desktop, joins
# its X display and D-Bus session, then execs the tool daemon.
# DISPLAY_NUM/CDP_PORT/GEOMETRY are already in the environment (EnvironmentFile=
# in the unit). The program's resource variables are not: programd reads
# /etc/cybertron/programs/<slug>.env itself and gives them to shell commands only.
set -u

slug="${1:-}"
case "$slug" in
    ""|*[!a-z0-9-]*|[!a-z]*) echo "programd-run: invalid slug" >&2; exit 64 ;;
esac
case "${DISPLAY_NUM:-}" in
    ""|*[!0-9]*) echo "programd-run: DISPLAY_NUM missing for ${slug}" >&2; exit 78 ;;
esac

# No desktop and no tools while a GPU can be opened from in here (any other exit code is no answer).
/opt/cybertron/vm/session/device-gate.sh
if [ "$?" -eq 77 ]; then exit 77; fi

run_dir="/run/cybertron/${slug}"
session_env="${run_dir}/session.env"

# The desktop unit is "started" as soon as its script is exec'd; wait for X and
# the session bus to really be there (up to 45 s), then let systemd retry.
# session.env is the signal: desktop-session.sh writes it once ITS X server
# accepts connections, root (gridctl session-prep) deletes a stale one before
# every desktop start, and only this program and root can write the directory.
# (Not the socket file in /tmp: a desktop that was started before an update
# may still live in a different /tmp than this unit.)
tries=0
while [ ! -s "$session_env" ]; do
    tries=$((tries + 1))
    if [ "$tries" -gt 180 ]; then
        echo "programd-run: desktop :${DISPLAY_NUM} did not come up" >&2
        exit 1
    fi
    sleep 0.25
done

export HOME="${HOME:-/home/program-${slug}}"
export USER="${USER:-program-${slug}}"
export LOGNAME="$USER"
export SHELL=/bin/bash
export LANG="${LANG:-C.UTF-8}"
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:${HOME}/.local/bin"

# session.env is written by this same user (desktop-session.sh --inner).
while IFS='=' read -r key value; do
    case "$key" in
        DBUS_SESSION_BUS_ADDRESS|XDG_RUNTIME_DIR)
            [ -n "$value" ] && export "$key=$value" ;;
    esac
done < "$session_env"

export DISPLAY=":${DISPLAY_NUM}"
export XAUTHORITY="${HOME}/.Xauthority"
export XDG_CURRENT_DESKTOP=XFCE
export XDG_SESSION_TYPE=x11
export NO_AT_BRIDGE=1
export CYBERTRON_SLUG="$slug"
export PYTHONPATH=/opt/cybertron/common:/opt/cybertron/server:/opt/cybertron/programd
export PYTHONUNBUFFERED=1
export PYTHONDONTWRITEBYTECODE=1

mkdir -p "${HOME}/.cybertron/inbox" "${HOME}/.cybertron/chrome-profile"
touch "${HOME}/.cybertron/terminal.log"
rm -f "${run_dir}/programd.sock"
cd "$HOME" || exit 78
exec /usr/bin/python3 -m cybertron_programd --slug "$slug"
