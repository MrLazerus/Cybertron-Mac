"""Files in a program's home folder that the Code tab treats with more care. The control server (code_rules.py) and the
tool daemon (code.py, code_guard.py) have to agree on them. All paths are relative to the home folder, links followed."""

from __future__ import annotations

import fnmatch

# Passwords, keys and tokens, and Cybertron's own folder, where the browser keeps its logins. Each stands for
# itself and everything below it.
PRIVATE = (
    ".ssh", ".netrc", ".npmrc", ".pypirc", ".git-credentials", ".docker/config.json", ".aws", ".config/gh", ".cybertron",
    ".gnupg", ".kube", ".config/gcloud", ".config/git/credentials", ".cargo/credentials", ".cargo/credentials.toml")

# Read or run by something later, without anybody asking for it.
START_FILES = (
    ".bashrc", ".bash_profile", ".bash_login", ".bash_logout", ".bash_aliases", ".profile", ".zshrc", ".zprofile", ".zshenv",
    ".zlogin", ".zlogout", ".inputrc", ".gitconfig", ".npmrc", ".yarnrc", ".pypirc", ".netrc", ".curlrc", ".wgetrc", ".vimrc",
    ".pam_environment", ".xsession", ".xsessionrc", ".xprofile", ".xinitrc")
LATER = START_FILES + (
    "bin/*", ".config/systemd/user/*", ".ssh/*", ".config/*", ".local/*", ".cybertron/*", ".gnupg/*", ".docker/*", ".cargo/*",
    ".pip/*", ".mozilla/*")

# Looked at after every command (code_guard.py). Less than LATER: programs write to .config and .local all the time.
WATCHED_FOLDERS = (
    "bin", ".local/bin", ".config/systemd/user", ".local/share/systemd/user", ".config/autostart", ".config/environment.d",
    ".config/git", ".ssh")


def private(path: str) -> bool:
    path = path.casefold()          # harmless where names differ by case, and right where they do not
    return any(path == place or path.startswith(place + "/") for place in PRIVATE)


def runs_later(path: str) -> bool:
    """Start files of the shell, settings of tools, programs found by name, hooks and settings of git."""
    path = path.casefold()
    return (any(fnmatch.fnmatchcase(path, pattern) for pattern in LATER) or path == "bin" or "/.git/" in "/" + path + "/"
            or path.rsplit("/", 1)[-1] == ".envrc")
