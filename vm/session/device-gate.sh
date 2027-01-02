#!/bin/bash
# Run by desktop-session.sh and programd-run.sh first of all, inside the program's unit and as its
# user: can a GPU be opened from here? Exit 77 when it can, and then the unit does not go on.
# The units close every device in two ways (see cybertron-desktop@.service). This looks at the
# result, so it only stops a program where a GPU is really within reach.
set -u

dev="${1:-/dev}"
for node in "$dev"/dxg "$dev"/kfd "$dev"/nvidia* "$dev"/dri/*; do
    if [ ! -e "$node" ] || [ -d "$node" ]; then continue; fi
    if ( : < "$node" ) 2>/dev/null; then
        echo "device-gate: ${node} can be opened" >&2
        echo "This desktop was not started, because programs could reach the computer's devices. Upgrade Cybertron again, or ask the person who looks after this computer." >&2
        exit 77
    fi
done
exit 0
