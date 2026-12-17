#!/bin/bash
# "PROGRAM TERMINAL": a read-only view of every shell command the program runs
# (programd appends to ~/.cybertron/terminal.log).
#   program-terminal.sh --window   open the terminal window (XFCE autostart)
#   program-terminal.sh            follow the log in the current terminal
set -u
log="${HOME}/.cybertron/terminal.log"

if [ "${1:-}" = "--window" ]; then
    exec xfce4-terminal --disable-server \
        --title="PROGRAM TERMINAL" --dynamic-title-mode=none \
        --hide-menubar --hide-toolbar \
        --geometry=118x30+48+72 \
        -x "$0"
fi

mkdir -p "${HOME}/.cybertron"
touch "$log"
printf '\033[1;36m== PROGRAM TERMINAL == %s == live transcript of this program'"'"'s shell ==\033[0m\n' "${USER:-program}"
# -F survives truncation/rotation of the log
exec tail -n 200 -F "$log"
