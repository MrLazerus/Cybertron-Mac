"""What of a Cybertron folder is copied to the grid: vm/source-files.sh and the scripts that use it.

The installed code can be read by every program, so from a git checkout nothing that git ignores is
copied. The scripts run for real here, against small checkouts made with git; nothing is installed.
The Windows installer does the same in PowerShell (windows/tests/Test-CybertronScripts.ps1).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "vm" / "source-files.sh"
BASH = shutil.which("bash")
GIT = shutil.which("git")
WARNING = "git cannot list the files of the checkout"
CODE = {"README.md", "vm/provision.sh", "vm/gridctl", "vm/source-files.sh", "scripts/dev-parallels.sh", ".gitignore"}


class SourceFolder(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ct source-")).resolve()       # with a space, as on a Mac
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.src = self.tmp / "src"
        self.bin = self.tmp / "bin"                    # first on PATH: what a test puts there
        self.bin.mkdir()
        self.path = "%s:%s" % (self.bin, os.environ.get("PATH", "/usr/bin:/bin"))
        self.write("README.md")
        self.write("vm/provision.sh")
        self.write("vm/gridctl")
        self.write(".gitignore", "*.log\nbuild/\n")
        self.write("vm/source-files.sh", SCRIPT.read_text())
        self.write("scripts/dev-parallels.sh", (REPO / "scripts" / "dev-parallels.sh").read_text())

    def write(self, name, text="x\n"):
        path = self.src / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def tool(self, name, text):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + text)
        path.chmod(0o755)

    def env(self):
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(PATH=self.path, HOME=str(self.tmp), GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
                   LC_ALL="C")
        return env

    def git(self, *args, cwd=None):
        subprocess.run([GIT, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "init.defaultBranch=main"]
                       + list(args), cwd=str(cwd or self.src), env=self.env(), check=True,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def checkout(self):
        self.git("init", "-q")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "x")

    def add_private_files(self):
        """Ignored by .gitignore and, as a file and as a folder, by this checkout's own exclude list."""
        self.write("run.log")
        self.write("build/out.txt")
        self.write("private.txt")
        self.write(".private/a/notes.txt")
        exclude = self.src / ".git" / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        exclude.write_text("private.txt\n.private/\n")

    def run_script(self, src=None):
        return subprocess.run([BASH, str(SCRIPT), str(src or self.src)], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=self.env(), cwd=str(self.tmp))

    def names(self, src=None):
        proc = self.run_script(src)
        self.assertEqual((proc.returncode, proc.stderr), (0, b""))
        self.assertTrue(proc.stdout.endswith(b"\0"))
        return proc.stdout[:-1].decode("utf-8").split("\0")

    def files(self):
        """The same without the leading ./, for a checkout."""
        names = self.names()
        self.assertEqual([n for n in names if not n.startswith("./")], [])
        self.assertEqual(len(names), len(set(names)))
        return {n[2:] for n in names}

    def assert_everything_with_a_warning(self):
        proc = self.run_script()
        self.assertEqual((proc.returncode, proc.stdout), (0, b".\0"))
        self.assertIn(WARNING, proc.stderr.decode())


@unittest.skipUnless(BASH, "bash not available")
class FolderTests(SourceFolder):
    def test_a_folder_that_is_no_checkout_is_copied_whole(self):
        self.write("run.log")
        self.tool("git", 'echo "git was asked" >&2\nexit 1\n')
        self.assertEqual(self.names(), ["."])

    def test_usage(self):
        proc = subprocess.run([BASH, str(SCRIPT)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env())
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"")

    def test_parses_with_lf_line_endings(self):
        self.assertNotIn(b"\r", SCRIPT.read_bytes())
        self.assertEqual(subprocess.run([BASH, "-n", str(SCRIPT)]).returncode, 0)

    def test_every_installer_uses_it(self):
        provision = (REPO / "vm" / "provision.sh").read_text()
        self.assertIn('bash "$SRC_DIR/vm/source-files.sh" "$SRC_DIR" | TAR_OPTIONS=--no-unquote tar -C "$SRC_DIR"', provision)
        scripts = [REPO / "vm" / "provision.sh", REPO / "scripts" / "dev-parallels.sh"]
        for path in scripts:                           # these two can meet GNU tar
            self.assertIn("TAR_OPTIONS=--no-unquote tar ", path.read_text(), path)
        if (REPO / "mac" / "cybertron").exists():
            scripts.append(REPO / "mac" / "cybertron")
        for path in scripts:
            text = path.read_text()
            self.assertIn("/vm/source-files.sh", text, path)
            self.assertIn("--null -T - -c", text, path)
            self.assertNotRegex(text, r"-cz?f - \.(?:\s|$)", path)     # nothing packs the whole folder


@unittest.skipUnless(BASH and GIT, "bash or git not available")
class CheckoutTests(SourceFolder):
    def setUp(self):
        super().setUp()
        self.checkout()

    def test_what_git_ignores_is_left_out(self):
        self.add_private_files()
        self.assertEqual(self.files(), CODE)

    def test_new_and_changed_files_are_copied(self):
        self.write("server/new.py")
        self.write("README.md", "changed\n")
        self.assertEqual(self.files(), CODE | {"server/new.py"})
        self.git("add", "server/new.py")
        self.assertEqual(self.files(), CODE | {"server/new.py"})

    def test_an_ignored_file_that_is_tracked_is_copied(self):
        self.write("kept.log")
        self.git("add", "-f", "kept.log")
        self.assertEqual(self.files(), CODE | {"kept.log"})

    def test_deleted_files_are_skipped(self):
        """tar would stop at the missing file."""
        (self.src / "README.md").unlink()
        self.assertEqual(self.files(), CODE - {"README.md"})

    def test_unusual_names(self):
        names = {"a b.txt", "-rf.txt", "line\nbreak.txt", "quote'\".txt", "*.txt", "é.txt", " lead.txt", "back\\slash.txt"}
        for name in names:
            self.write(name)
        self.assertEqual(self.files(), CODE | names)

    def test_links_are_copied_as_links(self):
        (self.src / "link").symlink_to("README.md")
        (self.src / "broken").symlink_to("nowhere")
        (self.src / "folder").symlink_to("vm")
        self.assertEqual(self.files(), CODE | {"link", "broken", "folder"})

    def test_a_tracked_folder_replaced_by_a_link(self):
        """git still lists its files; through the link they would be files of another folder."""
        other = self.tmp / "other"
        other.mkdir()
        (other / "gridctl").write_text("private\n")
        self.write("docs/gridctl")
        self.write("docs/deep/gridctl")
        self.git("add", "docs")
        shutil.rmtree(self.src / "docs")
        (self.src / "docs").symlink_to(other)
        self.assertEqual(self.files(), CODE | {"docs"})

    def test_gits_own_warnings_are_shown(self):
        """For example an exclude file that it cannot read: the files named there are not ignored then."""
        self.tool("git", "echo 'warning: unable to access .git/info/exclude' >&2\nexec \"%s\" \"$@\"\n" % GIT)
        proc = self.run_script()
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stderr.decode(), "warning: unable to access .git/info/exclude\n")
        self.assertIn(b"./README.md\0", proc.stdout)

    def test_variables_of_a_git_hook(self):
        other = self.tmp / "other"
        other.mkdir()
        self.git("init", "-q", cwd=other)
        self.add_private_files()
        env = dict(self.env(), GIT_DIR=str(other / ".git"), GIT_WORK_TREE=str(other), GIT_INDEX_FILE=str(other / "index"))
        proc = subprocess.run([BASH, str(SCRIPT), str(self.src)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        self.assertEqual((proc.returncode, proc.stderr), (0, b""))
        self.assertEqual({n[2:] for n in proc.stdout.decode().split("\0") if n}, CODE)

    def test_a_checkout_inside_this_one_is_left_out(self):
        inner = self.src / "other"
        self.write("other/file.txt")
        self.git("init", "-q", cwd=inner)
        self.git("add", ".", cwd=inner)
        self.git("commit", "-q", "-m", "x", cwd=inner)
        self.assertEqual(self.files(), CODE)

    def test_a_linked_worktree(self):
        """Its .git is a file."""
        tree = self.tmp / "tree"
        self.git("worktree", "add", "-q", str(tree))
        (tree / "run.log").write_text("x")
        self.assertTrue((tree / ".git").is_file())
        self.assertEqual({n[2:] for n in self.names(tree)}, CODE)

    def test_git_only_looks(self):
        index = self.src / ".git" / "index"
        os.utime(self.src / "README.md", (1, 1))               # git would like to refresh its index
        before = index.read_bytes()
        hook = self.tmp / "hook-ran"
        self.tool("monitor", 'touch "%s"\n' % hook)
        self.git("config", "core.fsmonitor", str(self.bin / "monitor"))
        hook.unlink(missing_ok=True)
        self.assertEqual(self.files(), CODE)
        self.assertEqual(index.read_bytes(), before)
        self.assertFalse(hook.exists())                        # provision.sh runs this as root

    def test_git_refuses(self):
        self.add_private_files()
        self.tool("git", "echo 'fatal: detected dubious ownership in repository' >&2\nexit 128\n")
        self.assert_everything_with_a_warning()

    def test_git_stops_halfway(self):
        self.tool("git", "printf 'vm/provision.sh\\0README.md\\0'\nexit 128\n")
        self.assert_everything_with_a_warning()

    def test_no_git(self):
        self.path = str(self.bin)
        self.assert_everything_with_a_warning()

    def test_damaged_checkout_inside_another_one(self):
        """git then answers for the checkout around it, with the wrong list."""
        inner = self.src / "inner"
        (inner / ".git").mkdir(parents=True)
        (inner / "vm").mkdir()
        for name in ("provision.sh", "gridctl"):
            (inner / "vm" / name).write_text("x")
        proc = self.run_script(inner)
        self.assertEqual((proc.returncode, proc.stdout), (0, b".\0"))
        self.assertIn(WARNING, proc.stderr.decode())

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_apples_placeholder_for_git_is_not_started(self):
        """Without the command line tools /usr/bin/git only opens an installation dialog."""
        self.tool("xcode-select", "exit 2\n")
        self.path = "%s:/usr/bin:/bin" % self.bin
        self.assert_everything_with_a_warning()


@unittest.skipUnless(BASH and GIT and (REPO / ".git").exists(), "not run from a git checkout")
class ThisCheckoutTests(unittest.TestCase):
    """The checkout these tests are in, whatever it holds."""

    def listed(self, *options):
        proc = subprocess.run([GIT, "--no-optional-locks", "-C", str(REPO), "ls-files", "-z"] + list(options),
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if proc.returncode:
            self.skipTest("git cannot read this checkout")
        return {os.fsdecode(name) for name in proc.stdout.split(b"\0") if name}

    def test_every_tracked_file_and_nothing_ignored(self):
        tracked = {name for name in self.listed() if os.path.lexists(REPO / name)}
        ignored = self.listed("--others", "--ignored", "--exclude-standard")
        proc = subprocess.run([BASH, str(SCRIPT), str(REPO)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual((proc.returncode, proc.stderr), (0, b""))
        names = {os.fsdecode(name)[2:] for name in proc.stdout.split(b"\0") if name}
        self.assertEqual(tracked - names, set())
        self.assertEqual(len(names & ignored), 0)      # the names stay out of the test output
        self.assertIn("vm/source-files.sh", names)


@unittest.skipUnless(BASH and GIT, "bash or git not available")
class CopyTests(SourceFolder):
    """The scripts' own copy commands, end to end."""

    def copied(self, folder):
        return {str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_symlink() or not p.is_dir()}

    def provision_copy(self):
        """The copy of provision.sh, without the swap that follows it."""
        text = (REPO / "vm" / "provision.sh").read_text()
        match = re.search(r'^    bash "\$SRC_DIR/vm/source-files\.sh".*?-xf -$', text, re.S | re.M)
        assert match, "copy not found in provision.sh"
        staging = self.tmp / "staging"
        shutil.rmtree(staging, True)
        staging.mkdir()
        script = 'set -Eeuo pipefail; umask 022; SRC_DIR="$1"; staging="$2"\n' + match.group(0)
        proc = subprocess.run([BASH, "-c", script, "provision", str(self.src), str(staging)], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, universal_newlines=True, env=self.env(), cwd=str(self.tmp))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return self.copied(staging), proc.stderr

    def test_provision(self):
        self.checkout()
        self.add_private_files()
        self.write("server/new file.py")
        odd = {"-rf.txt", "docs\\new.txt", "line\nbreak.txt", "*.txt"}       # \n: GNU tar reads it as a line break
        for name in odd:
            self.write(name)
        (self.src / "link").symlink_to("README.md")
        names, errors = self.provision_copy()
        self.assertEqual(names, CODE | odd | {"server/new file.py", "link"})
        self.assertEqual(errors, "")

    def test_provision_still_leaves_out_secrets_and_data_that_are_tracked(self):
        for name in (".env", ".env.local", "server/grid.db", "server/run.log", "server/__pycache__/m.pyc"):
            self.write(name)
        self.git("init", "-q")
        self.git("add", "-f", ".")
        self.git("commit", "-q", "-m", "x")
        self.assertEqual(self.provision_copy(), (CODE, ""))

    def test_provision_from_a_folder_that_is_no_checkout(self):
        self.write("build/out.txt")
        self.write("run.log")
        self.assertEqual(self.provision_copy(), (CODE | {"build/out.txt"}, ""))

    def test_provision_says_when_git_cannot_tell(self):
        self.checkout()
        self.add_private_files()
        self.tool("git", "exit 128\n")
        names, errors = self.provision_copy()
        self.assertEqual(names, CODE | {"build/out.txt", "private.txt", ".private/a/notes.txt"})
        self.assertIn(WARNING, errors)

    def dev_sync(self, rsync_in_vm=True):
        """scripts/dev-parallels.sh with a folder of this test as the VM's home."""
        home = self.tmp / "vm home"
        home.mkdir(exist_ok=True)
        # the remote command is ssh's last argument
        self.tool("ssh", 'for last; do :; done\n[ "$last" != "command -v rsync >/dev/null 2>&1" ] || exit %d\n'
                         'HOME="%s"; export HOME\ncd "$HOME" && exec "%s" -c "$last"\n'
                  % (0 if rsync_in_vm else 1, home, BASH))
        proc = subprocess.run([BASH, str(self.src / "scripts" / "dev-parallels.sh"), "user@vm", "--no-provision"],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                              env=self.env(), cwd=str(self.tmp))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return self.copied(home / "cybertron-src"), proc.stdout + proc.stderr

    def test_dev_sync(self):
        self.checkout()
        self.add_private_files()
        self.write("server/new.py")
        self.write("docs\\new.txt")
        old = self.tmp / "vm home" / "cybertron-src" / "private.txt"       # copied by an earlier version
        old.parent.mkdir(parents=True)
        old.write_text("x")
        self.tool("rsync", 'echo "rsync was used" >&2\nexit 1\n')
        names, output = self.dev_sync()
        self.assertEqual(names, CODE | {"server/new.py", "docs\\new.txt"})
        self.assertNotIn("rsync", output)

    def test_dev_sync_of_a_folder_that_is_no_checkout(self):
        self.write("build/out.txt")
        self.tool("rsync", 'echo "rsync $*"\n')
        names, output = self.dev_sync()
        self.assertEqual(names, set())
        self.assertIn("rsync -az --delete --exclude .git ", output)
        names, output = self.dev_sync(rsync_in_vm=False)
        self.assertEqual(names, CODE | {"build/out.txt"})
        self.assertIn("rsync not available", output)


if __name__ == "__main__":
    unittest.main()
