#!/bin/bash
# Regenerates mac/cybertron.icns (developer only; the file is committed and
# `cybertron install` just copies it). Same artwork as windows/cybertron.ico,
# rendered at 1024 px by windows/make-icon.py, then scaled with sips and packed
# with iconutil (both ship with macOS).
#
#     bash mac/make-icon.sh [python3]
set -eu -o pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
py="${1:-python3}"
work="$(mktemp -d "${TMPDIR:-/tmp}/cybertron-icon.XXXXXX")"
trap 'rm -rf "$work"' EXIT

"$py" "$here/../windows/make-icon.py" --png 1024 "$work/icon-1024.png"
set_dir="$work/cybertron.iconset"
mkdir "$set_dir"
for size in 16 32 128 256 512; do
    sips -z "$size" "$size" "$work/icon-1024.png" --out "$set_dir/icon_${size}x${size}.png" >/dev/null
    double=$((size * 2))
    if [ "$double" -eq 1024 ]; then
        cp "$work/icon-1024.png" "$set_dir/icon_${size}x${size}@2x.png"
    else
        sips -z "$double" "$double" "$work/icon-1024.png" --out "$set_dir/icon_${size}x${size}@2x.png" >/dev/null
    fi
done
iconutil -c icns -o "$here/cybertron.icns" "$set_dir"
echo "wrote $here/cybertron.icns ($(wc -c < "$here/cybertron.icns" | tr -d ' ') bytes)"
