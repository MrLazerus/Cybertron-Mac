#!/usr/bin/env bash
# What of a Cybertron folder is copied to the grid, as names for `tar --null -T -`.
#
#     bash vm/source-files.sh DIR
#
# DIR is a git checkout: the files git does not ignore, tracked ones and new ones.
# What git ignores (.gitignore, .git/info/exclude) can be private, and every
# program can read the installed code. Any other folder, such as a downloaded
# ZIP: "." for everything. The same, with a warning, when git cannot tell. The
# callers' --exclude options apply in every case. GNU tar would change names with
# a backslash: callers set TAR_OPTIONS=--no-unquote (macOS's tar ignores it).
# windows/Install-Cybertron.ps1 does the same in Get-PackFolder.
set -euo pipefail

dir="$1"

have_git() {
    case "$(command -v git)" in
        "") return 1 ;;
        # without Apple's command line tools this only opens an installation dialog
        /usr/bin/git) [ "$(uname -s)" != Darwin ] || xcode-select -p >/dev/null 2>&1 ;;
    esac
}

# Ends with //end, which is no file name, only when git has succeeded. What git
# itself has to say (why it refuses, an exclude file it cannot read) is shown.
# --full-name: a damaged .git makes git answer for a checkout around DIR, and
# then the names start with the way from there to DIR.
git_files() {
    unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE      # set in a git hook: another checkout
    have_git && git --no-optional-locks -c core.fsmonitor=false -C "$dir" \
        ls-files -z --full-name --cached --others --exclude-standard && printf '//end\0'
}

# A tracked folder was replaced by a link: git still lists the files that were in it.
below_link() {
    local parent="$1"
    while [[ "$parent" == */* ]]; do
        parent="${parent%/*}"
        if [ -L "$dir/$parent" ]; then return 0; fi
    done
    return 1
}

if [ ! -e "$dir/.git" ]; then
    printf '.\0'
    exit 0
fi

files=()
complete=0
found=0
while IFS= read -r -d '' name; do
    case "$name" in
        //end) complete=1; continue ;;
        vm/provision.sh) found=1 ;;         # else this is the list of some other checkout
    esac
    if below_link "$name"; then continue; fi
    # not a tracked file that was deleted, and not a checkout inside this one ("name/")
    if [ -f "$dir/$name" ] || [ -L "$dir/$name" ]; then files+=("./$name"); fi
done < <(git_files)

if [ "$complete" -eq 1 ] && [ "$found" -eq 1 ]; then
    printf '%s\0' "${files[@]}"
else
    echo "[cybertron] WARNING: git cannot list the files of the checkout $dir, so files that git ignores are copied to the grid too. Programs can read them there." >&2
    printf '.\0'
fi
