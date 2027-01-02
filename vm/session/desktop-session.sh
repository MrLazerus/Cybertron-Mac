#!/bin/bash
# Cybertron desktop session for one program. Runs as program-<slug> from
# cybertron-desktop@<slug>.service (which loads /etc/cybertron/programs/<slug>.conf
# into the environment and runs `gridctl session-prep` as root first).
#
#   1. clean stale X locks/sockets, create the X authority cookie
#   2. start Xtigervnc on the unix socket /run/cybertron/<slug>/vnc.sock
#   3. start XFCE inside its own D-Bus session
#   4. exit non-zero when X or the session dies, so systemd restarts the unit
#
# There is deliberately NO PAM/logind session and no `systemd --user` manager:
# every process of the desktop stays in the unit's cgroup and sandbox. /tmp is
# the program's private one (BindPaths= in the unit), so the X lock and socket
# below cannot be touched by other programs.
set -u

if [ "${1:-}" = "--inner" ]; then
    # Second stage: we are inside `dbus-run-session`, DBUS_SESSION_BUS_ADDRESS is set.
    slug="${2:?slug}"
    run_dir="/run/cybertron/${slug}"
    umask 027
    {
        printf 'DISPLAY=%s\n' "$DISPLAY"
        printf 'XAUTHORITY=%s\n' "$XAUTHORITY"
        printf 'DBUS_SESSION_BUS_ADDRESS=%s\n' "${DBUS_SESSION_BUS_ADDRESS:-}"
        printf 'XDG_RUNTIME_DIR=%s\n' "${XDG_RUNTIME_DIR:-}"
    } > "${run_dir}/session.env.tmp" && mv -f "${run_dir}/session.env.tmp" "${run_dir}/session.env"
    umask 022
    exec startxfce4
fi

slug="${1:-}"
case "$slug" in
    ""|*[!a-z0-9-]*|[!a-z]*) echo "desktop-session: invalid slug" >&2; exit 64 ;;
esac

# No desktop and no tools while a GPU can be opened from in here (any other exit code is no answer).
/opt/cybertron/vm/session/device-gate.sh
if [ "$?" -eq 77 ]; then exit 77; fi

conf="/etc/cybertron/programs/${slug}.conf"
if [ -z "${DISPLAY_NUM:-}" ] && [ -r "$conf" ]; then
    # root-owned 0644 file with KEY=value lines only
    # shellcheck disable=SC1090
    . "$conf"
fi
case "${DISPLAY_NUM:-}" in
    ""|*[!0-9]*) echo "desktop-session: DISPLAY_NUM missing for ${slug}" >&2; exit 78 ;;
esac
GEOMETRY="${GEOMETRY:-1440x900}"
case "$GEOMETRY" in
    *[!0-9x]*|x*|*x) GEOMETRY=1440x900 ;;
esac

run_dir="/run/cybertron/${slug}"
vnc_sock="${run_dir}/vnc.sock"
if [ ! -d "$run_dir" ] || [ ! -w "$run_dir" ]; then
    echo "desktop-session: ${run_dir} missing or not writable (gridctl session-prep did not run?)" >&2
    exit 78
fi

export HOME="${HOME:-/home/program-${slug}}"
export USER="${USER:-program-${slug}}"
export LOGNAME="$USER"
export SHELL=/bin/bash
if [ -z "${LANG:-}" ] && [ -r /etc/default/locale ]; then
    # system locale (what pam_env would have set); parsed, never sourced
    LANG="$(sed -n 's/^LANG="\{0,1\}\([A-Za-z0-9_.@-]*\)"\{0,1\}$/\1/p' /etc/default/locale | head -n 1)"
fi
export LANG="${LANG:-C.UTF-8}"
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:${HOME}/.local/bin"
export XAUTHORITY="${HOME}/.Xauthority"
export XDG_SESSION_TYPE=x11
export XDG_CURRENT_DESKTOP=XFCE
export XDG_SESSION_DESKTOP=xfce
export XDG_CONFIG_DIRS="${XDG_CONFIG_DIRS:-/etc/xdg}"
export XDG_DATA_DIRS="${XDG_DATA_DIRS:-/usr/local/share:/usr/share}"
export NO_AT_BRIDGE=1
# Private runtime dir (0700, ours). Not /run/user/<uid>: that one belongs to
# logind, and this session intentionally is not a logind session.
xdg_dir="${run_dir}/xdg"
if [ -L "$xdg_dir" ] || { [ -e "$xdg_dir" ] && [ ! -d "$xdg_dir" ]; }; then rm -f "$xdg_dir"; fi
mkdir -p "$xdg_dir" && chmod u=rwx,go=,g-s "$xdg_dir" || { echo "desktop-session: cannot create ${xdg_dir}" >&2; exit 78; }
export XDG_RUNTIME_DIR="$xdg_dir"
cd "$HOME" || exit 78

# Stale files from a previous run (root already cleaned up in session-prep).
rm -f "/tmp/.X${DISPLAY_NUM}-lock" "/tmp/.X11-unix/X${DISPLAY_NUM}" "$vnc_sock" "${run_dir}/session.env" 2>/dev/null

# X authority: other local users (other programs) must not be able to open this display.
rm -f "$XAUTHORITY"
( umask 077; : > "$XAUTHORITY" )
cookie="$(mcookie)"
xauth -q -f "$XAUTHORITY" add ":${DISPLAY_NUM}" . "$cookie"
xauth -q -f "$XAUTHORITY" add "$(hostname)/unix:${DISPLAY_NUM}" . "$cookie"

# ---------------------------------------------------------------------------
# THE Xtigervnc INVOCATION (TigerVNC 1.13, Ubuntu 24.04). Verify on a real VM:
#     ss -ltnp | grep -i vnc        -> must print nothing (no TCP listener)
#     ss -lxp  | grep vnc.sock      -> the unix socket
#
# The viewer connection is the unix socket only; authentication is the socket's
# file permission (0660, group cybertron through the setgid run dir), hence
# SecurityTypes None.
#
# Disabling the TCP listener - alternatives, in order of preference:
#   a) -rfbport -1            documented "disable TCP" value (used below)
#   b) -rfbunixpath alone     older builds listen on EITHER unix OR tcp, so the
#                             unix path already disables TCP; -rfbport -1 is
#                             then just ignored
#   c) -localhost             binds any TCP listener to loopback only (kept
#                             below as a second layer in case a) is not honoured)
#   d) -UseIPv4=0 -UseIPv6=0  no address families left to listen on
#   e) the nft table drops 5910-6255/tcp from outside and rejects it for program
#      uids on loopback (gridctl firewall-sync) regardless of the above
# If a) makes Xtigervnc refuse to start on some build, put the replacement
# flags (for example "-localhost" or "-UseIPv4=0 -UseIPv6=0") into
# /etc/cybertron/xvnc-tcp-flags (one line); it overrides XVNC_TCP_FLAGS here.
# ---------------------------------------------------------------------------
XVNC_TCP_FLAGS="-rfbport -1 -localhost"
if [ -r /etc/cybertron/xvnc-tcp-flags ]; then
    XVNC_TCP_FLAGS="$(head -n 1 /etc/cybertron/xvnc-tcp-flags | tr -cd 'A-Za-z0-9=_ .-')"
fi
# shellcheck disable=SC2086
Xtigervnc ":${DISPLAY_NUM}" \
    -geometry "$GEOMETRY" -depth 24 -dpi 96 \
    -desktop "CYBERTRON ${slug}" \
    -auth "$XAUTHORITY" -nolisten tcp \
    -SecurityTypes None \
    -rfbunixpath "$vnc_sock" -rfbunixmode 0660 \
    $XVNC_TCP_FLAGS \
    -AlwaysShared -AcceptSetDesktopSize=0 \
    -s 0 &
x_pid=$!
# (X is started before anything slow happens: `gridctl session-prep` has just
# made sure nobody else holds this display's socket name.)

session_pid=""
stopping=0
cleanup() {
    [ -n "$session_pid" ] && kill -TERM "$session_pid" 2>/dev/null
    kill -TERM "$x_pid" 2>/dev/null
    wait 2>/dev/null
    rm -f "$vnc_sock" "${run_dir}/session.env" 2>/dev/null
}
on_term() {
    stopping=1
    cleanup
    exit 0
}
trap on_term TERM INT HUP

# Program state dir (SPEC section 1) and desktop defaults (no-op once applied).
mkdir -p "${HOME}/.cybertron/inbox" "${HOME}/.cybertron/chrome-profile"
touch "${HOME}/.cybertron/terminal.log"
/opt/cybertron/vm/session/program-defaults.sh || echo "desktop-session: program-defaults failed (continuing)" >&2

# Wait for the X socket (up to ~20 s), failing fast if X died.
tries=0
while [ ! -S "/tmp/.X11-unix/X${DISPLAY_NUM}" ]; do
    if ! kill -0 "$x_pid" 2>/dev/null; then
        wait "$x_pid"
        echo "desktop-session: Xtigervnc exited during startup (status $?)" >&2
        exit 1
    fi
    tries=$((tries + 1))
    if [ "$tries" -gt 200 ]; then
        echo "desktop-session: X socket did not appear" >&2
        cleanup
        exit 1
    fi
    sleep 0.1
done
export DISPLAY=":${DISPLAY_NUM}"
chmod 0660 "$vnc_sock" 2>/dev/null

dbus-run-session -- "$0" --inner "$slug" &
session_pid=$!

# Block until either the X server or the XFCE session ends.
wait -n "$x_pid" "$session_pid"
status=$?
[ "$stopping" = 1 ] && exit 0
if kill -0 "$x_pid" 2>/dev/null; then
    echo "desktop-session: XFCE session ended (status ${status}); restarting desktop" >&2
else
    echo "desktop-session: Xtigervnc died (status ${status}); restarting desktop" >&2
fi
cleanup
# Always a failure exit: systemd (Restart=on-failure) brings the desktop back.
exit 1
