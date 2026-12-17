#!/bin/bash
# Runs once inside each XFCE session (autostart entry written by
# program-defaults.sh). Things that can only be done against the live session.
set -u

# Never blank or power down the virtual screen: somebody may be watching.
xset s off 2>/dev/null
xset s noblank 2>/dev/null
xset -dpms 2>/dev/null

wallpaper=/opt/cybertron/vm/assets/wallpaper.png
[ -r "$wallpaper" ] || wallpaper=/opt/cybertron/vm/assets/wallpaper.svg

if command -v xfconf-query >/dev/null 2>&1 && [ -r "$wallpaper" ]; then
    # xfdesktop names its backdrop properties after the RandR output
    # ("monitorVNC-0" under Xtigervnc). Give it a moment to create them, then
    # set every one that exists, plus the names we expect.
    sleep 2
    monitors="$(xrandr --listmonitors 2>/dev/null | awk 'NR>1 {print $NF}')"
    props="$(xfconf-query -c xfce4-desktop -l 2>/dev/null | grep '/last-image$')"
    for monitor in $monitors VNC-0; do
        props="${props}
/backdrop/screen0/monitor${monitor}/workspace0/last-image"
    done
    printf '%s\n' "$props" | sort -u | while IFS= read -r prop; do
        [ -n "$prop" ] || continue
        base="${prop%/last-image}"
        xfconf-query -c xfce4-desktop -p "$prop" -n -t string -s "$wallpaper" 2>/dev/null
        xfconf-query -c xfce4-desktop -p "${base}/image-style" -n -t int -s 5 2>/dev/null
        xfconf-query -c xfce4-desktop -p "${base}/color-style" -n -t int -s 0 2>/dev/null
    done
    xfdesktop --reload >/dev/null 2>&1 &
fi

# xfdesktop asks before running "untrusted" launchers when gvfs metadata is
# available; mark ours as trusted (harmless no-op without gvfs).
if command -v gio >/dev/null 2>&1; then
    for launcher in "${HOME}"/Desktop/cybertron-*.desktop; do
        [ -f "$launcher" ] || continue
        sum="$(sha256sum "$launcher" | awk '{print $1}')"
        gio set -t string "$launcher" metadata::xfce-exe-checksum "$sum" 2>/dev/null
    done
fi
exit 0
