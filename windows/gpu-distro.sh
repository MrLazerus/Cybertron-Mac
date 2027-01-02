#!/bin/bash
# The inside of the "Cybertron-GPU" WSL distribution (Use GPU, Preview). windows/Cybertron-Gpu.ps1 sends this file in
# and calls it; people do not. Not yet run in a real distribution.
#
# As root:     setup | code | take SHA256 SIZE | install LIST | remove-install | add-model NAME | remove-model NAME
#              mark halt|lock|end-jobs | unmark halt|lock
# As the service's account:     serve | ctl WORD... | relay | alive | notes
#
# What is installed belongs to root, so the service (and a job even less) cannot change it. The service's account owns
# its data and nothing else. Data comes in through standard input: no drive of Windows is mounted here.
# The two CYBERTRON_GPU_* folders below are for tests/test_windows_gpu.py.
set -u
umask 022

BASE="${CYBERTRON_GPU_BASE:-/opt/cybertron-gpu}"
DATA="${CYBERTRON_GPU_DATA:-/var/lib/cybertron-gpu}"
ETC="${CYBERTRON_GPU_ETC:-/etc}"
ACCOUNT="${CYBERTRON_GPU_ACCOUNT:-cybertron-gpu}"
GPU="$DATA/gpu"
SHARE="$DATA/share/hostgpu"
DOWNLOADS="$BASE/downloads"
PYTHON="$BASE/venv/bin/python3"
MARKER="$ETC/.cybertron-gpu"
BACKEND=windows-cuda-wsl

fail() { printf '%s\n' "$1" >&2; exit 1; }
is_sha() { [ "${#1}" -eq 64 ] && case "$1" in *[!0123456789abcdef]*) false ;; esac; }
is_file_name() { case "$1" in ''|.*|-*|*[!A-Za-z0-9._+-]*) false ;; esac; }
is_model() { [ "${#1}" -ge 1 ] && [ "${#1}" -le 40 ] && case "$1" in -*|*[!abcdefghijklmnopqrstuvwxyz0123456789-]*) false ;; esac; }
sha_of() { sha256sum "$1" | cut -d ' ' -f 1; }
ours() { [ -f "$MARKER" ] || fail "this is not the distribution of Use GPU"; }

# Nothing of the caller's environment, no start folder on Python's search path.
private() {
    local run="$1"; shift
    env -i HOME="$DATA" USER="$ACCOUNT" LOGNAME="$ACCOUNT" PATH=/usr/bin:/bin LANG=C.UTF-8 TMPDIR=/tmp "$run" -I "$@"
}

setup() {
    if ! id "$ACCOUNT" >/dev/null 2>&1; then
        useradd --system --user-group --home-dir "$DATA" --no-create-home --shell /usr/sbin/nologin "$ACCOUNT" ||
            fail "the account could not be made"
    fi
    mkdir -p "$BASE/bin" "$DOWNLOADS" "$SHARE" "$GPU" || fail "the folders could not be made"
    chmod 755 "$BASE" "$BASE/bin" "$DATA" "$DATA/share" "$SHARE"
    chmod 700 "$DOWNLOADS" "$GPU"
    chown "$ACCOUNT:$ACCOUNT" "$GPU" || fail "the folder could not be given to the service"
    # No drive of Windows, no Windows program from here, and no systemd: only what the helper starts runs.
    cat > "$ETC/wsl.conf" <<'CONF' || fail "wsl.conf could not be written"
[automount]
enabled=false
mountFsTab=false
[interop]
enabled=false
appendWindowsPath=false
[boot]
systemd=false
[gpu]
enabled=true
[user]
default=cybertron-gpu
CONF
    : > "$MARKER"
}

# Our own files, as a tar on standard input. Copied anew before each start, so that they are always the helper's.
code() {
    local part to
    ours
    rm -rf "$SHARE.new" && mkdir -p "$SHARE.new" && tar -C "$SHARE.new" --no-same-owner --no-same-permissions -xf - ||
        fail "the files did not arrive"
    for part in cybertron_common cybertron_hostgpu; do
        [ -f "$SHARE.new/$part/__init__.py" ] || fail "$part is missing"
    done
    find "$SHARE.new" ! -type d ! -type f | grep -q . && fail "there is something else than files"
    chmod -R a+rX "$SHARE.new"
    rm -rf "$SHARE" && mv "$SHARE.new" "$SHARE" || fail "the files could not be put in place"
    [ -x "$PYTHON" ] || return 0
    to="$(private "$PYTHON" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"
    case "$to" in "$BASE"/venv/*) ;; *) fail "the packages are not where they have to be" ;; esac
    for part in cybertron_common cybertron_hostgpu; do
        rm -rf "$to/$part.new" && cp -R "$SHARE/$part" "$to/$part.new" && rm -rf "${to:?}/$part" &&
            mv "$to/$part.new" "$to/$part" || fail "the files could not be put in place"
    done
}

# One downloaded file. Windows looked at it already; it is looked at again after the way in.
take() {
    ours
    is_sha "$1" && case "$2" in ''|*[!0-9]*) false ;; esac || fail "wrong use"
    if [ -f "$DOWNLOADS/$1" ] && [ "$(sha_of "$DOWNLOADS/$1")" = "$1" ]; then cat > /dev/null; return 0; fi
    cat > "$DOWNLOADS/.new" || fail "the file did not arrive"
    [ "$(wc -c < "$DOWNLOADS/.new" | tr -d ' ')" = "$2" ] && [ "$(sha_of "$DOWNLOADS/.new")" = "$1" ] ||
        { rm -f "$DOWNLOADS/.new"; fail "the file is not the expected one"; }
    mv -f "$DOWNLOADS/.new" "$DOWNLOADS/$1"
}

# The official source archive of llama.cpp has one top folder, llama.cpp-<commit>. Keep only the converter and its files.
llama_converter() {
    local work="$1" top suffix
    top="$(ls -A "$work")"
    case "$top" in llama.cpp-*) ;; *) return 1 ;; esac
    suffix="${top#llama.cpp-}"
    [ "${#suffix}" -eq 40 ] || return 1
    case "$suffix" in *[!0-9a-f]*) return 1 ;; esac
    top="$work/$top"
    [ -d "$top" ] && [ ! -L "$top" ] || return 1
    [ -f "$top/convert_hf_to_gguf.py" ] && [ -d "$top/conversion" ] && [ -d "$top/gguf-py" ] &&
        [ -d "$top/models" ] && [ ! -L "$top/models" ] && [ -d "$top/models/templates" ] && [ -f "$top/LICENSE" ] || return 1
    mkdir "$work/converter" "$work/converter/models" &&
        mv "$top/convert_hf_to_gguf.py" "$top/conversion" "$top/gguf-py" "$top/LICENSE" "$work/converter/" &&
        mv "$top/models/templates" "$work/converter/models/templates" || return 1
    [ -z "$(find "$work/converter" ! -type d ! -type f -print)" ] || return 1
    rm -rf "$top"
}

# unpack SHA256 FOLDER: exactly one folder with the expected name is in the archive,
# or the official source of llama.cpp for the converter.
unpack() {
    local work ok=0
    work="$(mktemp -d "$BASE/.unpack.XXXXXX")" || return 1
    if tar -C "$work" --no-same-owner -xzf "$DOWNLOADS/$1"; then
        ok=1
        if [ "$(basename "$2")" = converter ] && [ "$(ls -A "$work")" != converter ]; then
            llama_converter "$work" || ok=0
        fi
    fi
    if [ "$ok" = 1 ] && [ "$(ls -A "$work")" = "$(basename "$2")" ]; then
        rm -rf "$2" && mv "$work/$(basename "$2")" "$2" && rm -rf "$work"
    else rm -rf "$work"; return 1; fi
}

# The list on standard input, one file per line: KIND SHA256 NAME PACKAGE VERSION ("-" where there is none).
# Without the network: everything that is needed was taken in before.
install_list() {
    local kind sha name package version wheels wants debs=()
    ours
    case "$1" in install|converter) ;; *) fail "wrong use" ;; esac
    wheels="$(mktemp -d "$BASE/.wheels.XXXXXX")" || fail "there is no space"
    wants="$wheels/wants.txt"; : > "$wants"
    [ "$1" = converter ] || rm -rf "$BASE/venv" "$BASE/python"
    while read -r kind sha name package version; do
        is_sha "$sha" && is_file_name "$name" && [ -f "$DOWNLOADS/$sha" ] || fail "the list is damaged"
        case "$kind" in
            runtime) unpack "$sha" "$BASE/python" || fail "the private Python could not be unpacked" ;;
            folder) unpack "$sha" "$BASE/converter" && rm -f "$GPU/converter" && ln -s "$BASE/converter" "$GPU/converter" ||
                fail "the converter could not be unpacked" ;;
            deb) cp "$DOWNLOADS/$sha" "$wheels/$name" && debs+=("$wheels/$name") || fail "there is no space" ;;
            wheel)
                is_file_name "$package" && is_file_name "$version" || fail "the list is damaged"
                cp "$DOWNLOADS/$sha" "$wheels/$name" || fail "there is no space"
                printf '%s==%s --hash=sha256:%s\n' "$package" "$version" "$sha" >> "$wants" ;;
            *) fail "the list is damaged" ;;
        esac
    done
    [ "${#debs[@]}" -eq 0 ] || dpkg -i "${debs[@]}" >&2 || fail "a system package could not be installed"
    if [ "$1" = install ]; then private "$BASE/python/bin/python3" -m venv "$BASE/venv" >&2 || fail "the private Python does not work"; fi
    if [ -s "$wants" ]; then
        private "$PYTHON" -m pip --isolated --disable-pip-version-check --no-cache-dir install --no-index --no-deps \
            --require-hashes --only-binary :all: --find-links "$wheels" -r "$wants" >&2 || fail "the packages could not be installed"
    fi
    rm -rf "$wheels" "$DOWNLOADS"; mkdir -m 700 "$DOWNLOADS"
    rm -f "$GPU/checked.json"
}

remove_install() {
    ours
    rm -rf "$BASE/venv" "$BASE/python" "$BASE/converter" "$DOWNLOADS" "$GPU/converter" "$GPU/checked.json" || fail "not everything could be removed"
    mkdir -m 700 "$DOWNLOADS"
}

# add-model NAME: SHA256 NAME-OF-THE-FILE per line. The record is written by the service's own code, which looks at
# every file again and compares it with the list of this version.
add_model() {
    local sha name stage models="$GPU/workspace/models"
    ours
    is_model "$1" && [ -x "$PYTHON" ] || fail "wrong use"
    stage="$(mktemp -d "$BASE/.model.XXXXXX")" || fail "there is no space"
    while read -r sha name; do
        is_sha "$sha" && is_file_name "$name" && mv -f "$DOWNLOADS/$sha" "$stage/$name" || { rm -rf "$stage"; fail "the list is damaged"; }
    done
    chown -R "$ACCOUNT:$ACCOUNT" "$stage" && chmod 700 "$stage"
    runuser -u "$ACCOUNT" -- mkdir -p -m 700 "$GPU/workspace" "$models" &&
        rm -rf "${models:?}/$1" && mv "$stage" "$models/$1" || { rm -rf "$stage"; fail "there is no space"; }
    runuser -u "$ACCOUNT" -- "$0" ctl --name "$1" --table "$SHARE/gpu-models.json" add-model ||
        { rm -rf "${models:?}/$1" "$models/_$1.json"; fail "the model is not one that can be used"; }
}

remove_model() {
    ours
    is_model "$1" || fail "wrong use"
    rm -f "$GPU/workspace/models/_$1.json" && rm -rf "${GPU:?}/workspace/models/$1"
}

mark_name() { case "$1" in halt) printf HALT ;; lock) printf LOCK ;; end-jobs) printf run/end-jobs ;; *) fail "wrong use" ;; esac; }

[ $# -ge 1 ] || fail "wrong use"
word="$1"; shift
case "$word:$#" in
    setup:0) setup ;;
    code:0) code ;;
    take:2) take "$1" "$2" ;;
    install:1) install_list "$1" ;;
    remove-install:0) remove_install ;;
    add-model:1) add_model "$1" ;;
    remove-model:1) remove_model "$1" ;;
    mark:1) ours; name="$(mark_name "$1")" && : > "$GPU/$name" && chown "$ACCOUNT:$ACCOUNT" "$GPU/$name" ;;
    unmark:1) ours; name="$(mark_name "$1")" && rm -f "$GPU/$name" ;;
    serve:0) umask 077; mkdir -p "$GPU/run" && private "$PYTHON" -m cybertron_hostgpu --home "$GPU" --backend "$BACKEND" ;;
    ctl:*) private "$PYTHON" -m cybertron_hostgpu.ctl --home "$GPU" "$@" < /dev/null ;;
    relay:0) private "$PYTHON" -m cybertron_hostgpu.relay connect "$GPU/run/link.sock" ;;
    alive:0) umask 077; mkdir -p "$GPU/run" && touch "$GPU/run/helper-alive" ;;
    notes:0) umask 077; cat >> "$GPU/audit-waiting.jsonl" ;;
    *) fail "wrong use" ;;
esac
