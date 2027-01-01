#!/usr/bin/env bash
# Sync this repository to an Ubuntu 24.04 VM over ssh and (re)provision it.
#
#   scripts/dev-parallels.sh <ssh-target> [options] [-- provision options]
#
#   <ssh-target>   user@host of the VM (Parallels, UTM, VMware, Hyper-V, ...).
#                  The user needs sudo; with a password, ssh asks for it.
# Options
#   --full         run the full provisioning (apt packages, browser). Default:
#                  full on the first run, --skip-packages afterwards.
#   --programs         also restart every program desktop (kills their browsers). The
#                  tool daemons are restarted on every provisioning anyway;
#                  desktops need this only when their systemd units changed.
#   --no-provision only copy the code to ~/cybertron-src on the VM
#   -p PORT        ssh port (default 22)
#
# Examples
#   scripts/dev-parallels.sh parallels@10.211.55.5
#   scripts/dev-parallels.sh grid@192.168.64.7 --full -- --with-node
set -euo pipefail

usage() { sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'; }

target=""
full=0
programs=0
provision=1
ssh_port=22
extra=()
while [ $# -gt 0 ]; do
    case "$1" in
        --full) full=1; shift ;;
        --programs) programs=1; shift ;;
        --no-provision) provision=0; shift ;;
        -p) ssh_port="${2:-}"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        --) shift; extra=("$@"); break ;;
        -*) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
        *)
            if [ -n "$target" ]; then echo "only one ssh target is allowed" >&2; exit 2; fi
            target="$1"; shift ;;
    esac
done
if [ -z "$target" ]; then usage >&2; exit 2; fi
case "$target" in
    -*|*[!A-Za-z0-9@._:-]*) echo "invalid ssh target: $target" >&2; exit 2 ;;
esac
case "$ssh_port" in
    ""|*[!0-9]*) echo "invalid ssh port: $ssh_port" >&2; exit 2 ;;
esac

repo="$(cd "$(dirname "$0")/.." && pwd -P)"
[ -f "$repo/vm/provision.sh" ] || { echo "cannot find vm/provision.sh under $repo" >&2; exit 1; }

remote_dir="cybertron-src"
ssh_opts=(-p "$ssh_port" -o ConnectTimeout=10)
excludes=(.git .venv .pytest_cache node_modules __pycache__ .DS_Store)

echo ">> syncing $repo -> $target:~/$remote_dir"
ssh "${ssh_opts[@]}" "$target" "mkdir -p ~/$remote_dir"
# From a git checkout only what git does not ignore (vm/source-files.sh), with tar: it replaces the
# whole folder on the VM, while rsync --delete keeps excluded files that an earlier sync left there.
if [ ! -e "$repo/.git" ] && command -v rsync >/dev/null 2>&1 &&
    ssh "${ssh_opts[@]}" "$target" 'command -v rsync >/dev/null 2>&1'; then
    rsync_excludes=()
    for name in "${excludes[@]}"; do rsync_excludes+=(--exclude "$name"); done
    rsync -az --delete "${rsync_excludes[@]}" -e "ssh -p $ssh_port -o ConnectTimeout=10" \
        "$repo/" "$target:$remote_dir/"
else
    [ -e "$repo/.git" ] || echo "   (rsync not available on both sides: using tar over ssh)"
    tar_excludes=()
    for name in "${excludes[@]}"; do tar_excludes+=(--exclude "$name"); done
    # COPYFILE_DISABLE keeps macOS tar from adding ._AppleDouble files; TAR_OPTIONS: see source-files.sh
    bash "$repo/vm/source-files.sh" "$repo" \
        | COPYFILE_DISABLE=1 TAR_OPTIONS=--no-unquote tar -C "$repo" --no-xattrs "${tar_excludes[@]}" --null -T - -czf - \
        | ssh "${ssh_opts[@]}" "$target" "rm -rf ~/$remote_dir && mkdir -p ~/$remote_dir && tar -C ~/$remote_dir -xzf -"
fi

if [ "$provision" -eq 0 ]; then
    echo ">> copied; not provisioning (--no-provision)"
    exit 0
fi

args=""
if [ "$full" -eq 0 ]; then
    # /etc/cybertron/browser exists once a full provisioning has completed
    if ssh "${ssh_opts[@]}" "$target" 'test -s /etc/cybertron/browser && command -v Xtigervnc >/dev/null 2>&1'; then
        args="--skip-packages"
    else
        echo "   first run on this VM: doing the full provisioning"
    fi
fi
if [ "$programs" -eq 1 ]; then args="$args --restart-programs"; fi
if [ "${#extra[@]}" -gt 0 ]; then
    for item in "${extra[@]}"; do
        case "$item" in
            *[!A-Za-z0-9=._:-]*) echo "unsupported provision option: $item" >&2; exit 2 ;;
        esac
        args="$args $item"
    done
fi

echo ">> provisioning: sudo bash ~/$remote_dir/vm/provision.sh $args"
# -t: sudo may need to ask for a password
# The UI has no login: on a first install provision.sh lets exactly this machine (the ssh
# client) reach it. \${SSH_CLIENT%% *} is expanded by the VM's shell, before sudo drops it.
ssh -t "${ssh_opts[@]}" "$target" "sudo bash ~/$remote_dir/vm/provision.sh --allow-from-default \"\${SSH_CLIENT%% *}\" $args"

echo ">> service state"
ssh "${ssh_opts[@]}" "$target" 'systemctl is-active cybertron.service cybertron-firewall.service || true'
host="${target#*@}"
echo ">> done: http://${host}:7717/"
