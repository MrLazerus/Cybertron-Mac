"""Static and dry checks for the macOS launcher (mac/cybertron, mac/lima.yaml.in).

Nothing here starts a VM. The CLI is run against a stub `limactl` with HOME pointed at a
temporary directory, so argument handling, the guard rails, the generated plists and the
pinned-download checks are covered on any machine with bash; the plist lint and the bash
3.2 parse only run on macOS.
"""
from __future__ import annotations

import hashlib
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MAC = REPO / "mac"
CLI = MAC / "cybertron"
YAML = MAC / "lima.yaml.in"
BASH = shutil.which("bash")
IS_MAC = sys.platform == "darwin"
SYSTEM_BASH = "/bin/bash" if IS_MAC and os.path.exists("/bin/bash") else BASH


def cli_text():
    return CLI.read_text(encoding="utf-8")


def code_lines(text):
    """Script lines without full-line comments and without heredoc bodies."""
    out = []
    heredoc = None
    for line in text.splitlines():
        if heredoc is not None:
            if line.strip() == heredoc:
                heredoc = None
            continue
        stripped = line.lstrip()
        if stripped.startswith("#"):
            continue
        match = re.search(r"<<-?\s*'?([A-Z]+)'?", line)
        if match:
            heredoc = match.group(1)
        out.append(line)
    return out


def function_body(text, name):
    match = re.search(r"^%s\(\) \{\n(.*?)^\}\n" % re.escape(name), text, flags=re.S | re.M)
    assert match, "function %s not found" % name
    return match.group(1)


def yaml_constant(name):
    match = re.search(r'^%s="?([^"\s]*)"?' % name, cli_text(), flags=re.M)
    assert match, name
    return match.group(1)


class TestCliFile(unittest.TestCase):
    def test_exists_executable_shebang_lf(self):
        data = CLI.read_bytes()
        self.assertTrue(data.startswith(b"#!/bin/bash\n"))
        self.assertNotIn(b"\r\n", data)
        self.assertTrue(CLI.stat().st_mode & stat.S_IXUSR)
        for helper in (MAC / "make-icon.sh",):
            self.assertTrue(helper.read_bytes().startswith(b"#!/bin/bash\n"))
            self.assertTrue(helper.stat().st_mode & stat.S_IXUSR)

    @unittest.skipUnless(BASH, "bash not available")
    def test_parses(self):
        for shell in {BASH, SYSTEM_BASH}:
            for script in (CLI, MAC / "make-icon.sh"):
                proc = subprocess.run([shell, "-n", str(script)], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, "%s -n %s: %s" % (shell, script, proc.stderr))

    def test_bash32_and_bsd_heuristics(self):
        banned = {
            r"declare\s+-A": "associative arrays (bash 4)",
            r"\bmapfile\b|\breadarray\b": "mapfile (bash 4)",
            r"\$\{[A-Za-z_]+(,,|\^\^)": "case modification (bash 4)",
            r"&>>": "&>> (bash 4)",
            r"\bsed\s+(-[a-zA-Z]*\s+)*-r\b": "sed -r (GNU)",
            r"\bsed\s+-i(\s+-e|\s+'s)": "sed -i without a suffix argument (GNU)",
            r"\bgrep\s+(-[a-zA-Z]*\s+)*-P\b": "grep -P (GNU)",
            r"\breadlink\s+-f\b": "readlink -f (GNU)",
            r"\bdate\s+(-[a-zA-Z]*\s+)*-d\b": "date -d (GNU)",
            r"(^|[;|&]\s*|\s)timeout\s+\d": "timeout (coreutils)",
            r"\bstat\s+-c\b": "stat -c (GNU)",
            r"\bbase64\s+-w\b": "base64 -w (GNU)",
            r"(?<!guest )\bpython3?\b": "Python on the Mac",
            r"\bbrew\s+(install|upgrade|uninstall|reinstall)\b": "running brew for the user",
        }
        for number, line in enumerate(code_lines(cli_text()), 1):
            if re.match(r"\s*(say|info|warn|err|die|step|printf)\b", line.strip()) and "brew" in line:
                continue      # messages may tell the user about brew
            if re.match(r'GPU_(RUNTIME|RUNTIME_RUN|VENV_RUN)="\$GPU_(DIR|RUNTIME)/', line):
                continue      # the paths of the private Python that Use GPU installs below $CT_HOME/gpu
            if "python" in line:
                # the one other use: register-provider.py runs INSIDE the VM, fed on stdin
                self.assertEqual(line.strip(), 'guest python3 - "$@" < "$script"', line)
            for pattern, why in banned.items():
                self.assertIsNone(re.search(pattern, line), "line %d uses %s: %s" % (number, why, line))

    def test_every_limactl_call_goes_through_the_wrapper(self):
        text = cli_text()
        self.assertEqual(len(re.findall(r'^\s*LIMA_HOME=', text, flags=re.M)), 1)
        self.assertIn('LIMA_HOME="$CT_HOME/lima"\nexport LIMA_HOME', text)
        self.assertIn('lima_() { "$LIMACTL" "$@"; }', text)
        runs = [l for l in code_lines(text) if re.search(r'(^|[;&|{]\s*|\$\(\s*)"\$LIMACTL"\s', l.strip())]
        self.assertEqual(runs, ['lima_() { "$LIMACTL" "$@"; }'], "only lima_() may run $LIMACTL")
        for line in code_lines(text):
            # a bare `limactl ...` command would use the user's own Lima home
            self.assertNotRegex(line.strip(), r"^(limactl|LIMA_HOME=\S+ limactl)\s", line)
        # the version probe is the only other place a limactl binary is executed
        self.assertIn('limactl_version_of() { "$1" --version', text)

    def test_everything_written_lives_under_cybertron_home(self):
        text = cli_text()
        self.assertIn('CT_HOME="${CYBERTRON_HOME:-$DEFAULT_HOME}"', text)
        self.assertIn('DEFAULT_HOME="$(clean_path "$HOME")/.cybertron"', text)
        # The real app and LaunchAgent locations are used only for the default home.
        block = re.search(r'if \[ "\$CT_HOME" = "\$DEFAULT_HOME" \]; then\n(.*?)\nfi\n', text, flags=re.S).group(1)
        self.assertIn('APP_DIR="$HOME/Applications"', block)
        self.assertIn('AGENT_DIR="$HOME/Library/LaunchAgents"', block)
        self.assertIn('APP_DIR="$CT_HOME/Applications"', block)
        self.assertIn('AGENT_DIR="$CT_HOME/LaunchAgents"', block)
        self.assertIn('ID_SUFFIX=".$(basename', block)
        for line in code_lines(text):
            if "$HOME/" not in line or "DEFAULT_HOME" in line or "Caches/lima" in line:
                continue
            if line.strip() == 'for dir in /Applications "$HOME/Applications"; do':
                continue      # looking for a browser, read only
            if line.strip().endswith(";;"):
                continue      # case patterns (the uninstall safety check)
            self.assertIn(line.strip().split("=")[0], {'APP_DIR', 'AGENT_DIR'}, line)
        self.assertNotIn("~/.lima/", "\n".join(code_lines(text)).replace("~/.lima,", ""))

    def test_provision_call_is_loopback_only(self):
        body = function_body(cli_text(), "provision")
        self.assertIn('provision.sh" --bind 127.0.0.1 --port "$(port)"', body)
        self.assertNotIn("--allow-from", cli_text())
        self.assertNotIn("0.0.0.0", "\n".join(code_lines(cli_text())))

    def test_code_copy_is_clean(self):
        body = function_body(cli_text(), "copy_code")
        for flag in ("COPYFILE_DISABLE=1", "--no-xattrs", "--no-mac-metadata", "--uid 0", "--gid 0",
                     "--no-same-owner", "--exclude .git", "--exclude .venv", "--exclude __pycache__",
                     "--exclude ./docs/screenshots"):
            self.assertIn(flag, body)
        self.assertIn("/opt/cybertron-src", cli_text())

    def test_code_copy_leaves_secrets_and_data_behind(self):
        """The .gitignore patterns that hold secrets or data never reach the VM, where programs can
        read /opt; the copy in the VM is root-only, and provision.sh's copy to /opt/cybertron
        drops the same patterns (it serves the Windows and Linux installs as well)."""
        body = function_body(cli_text(), "copy_code")
        patterns = (".env", "'.env.*'", "'*.db'", "'*.db-wal'", "'*.db-shm'", "'*.log'")
        for pattern in patterns:
            self.assertIn("--exclude %s" % pattern, body)
        self.assertIn("mkdir -m 0700 -p '$GUEST_SRC.new'", body)
        self.assertIn("chmod 0700 '$GUEST_SRC.new'", body)
        provision = (REPO / "vm" / "provision.sh").read_text()
        copy = provision.split('tar -C "$SRC_DIR"', 1)[1].split("--null -T -", 1)[0]
        for pattern in patterns:
            self.assertIn("--exclude=%s" % (pattern if pattern.startswith("'") else "'%s'" % pattern), copy)
        gitignore = (REPO / ".gitignore").read_text().split()
        for pattern in (".env", ".env.*", "*.db", "*.db-wal", "*.db-shm", "*.log"):
            self.assertIn(pattern, gitignore)

    @unittest.skipUnless(IS_MAC and shutil.which("git"), "uses macOS's tar, and git")
    def test_code_copy_of_a_git_checkout(self):
        """Nothing that git ignores reaches the VM. copy_code runs for real; its `guest` keeps the archive."""
        tmp = Path(tempfile.mkdtemp(prefix="ct copy-")).resolve()
        self.addCleanup(shutil.rmtree, tmp, True)
        repo = tmp / "repo"
        for name in ("vm/provision.sh", "mac/cybertron", "-rf.txt", "run.log", "private/notes.txt", ".env",
                     "docs/screenshots/a.png", "server/__pycache__/m.pyc"):
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text("x\n")
        shutil.copyfile(REPO / "vm" / "source-files.sh", repo / "vm" / "source-files.sh")
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env.update(HOME=str(tmp), CYBERTRON_HOME=str(tmp / "home"), GIT_CONFIG_GLOBAL="/dev/null",
                   GIT_CONFIG_NOSYSTEM="1")
        code = {"vm/provision.sh", "vm/source-files.sh", "mac/cybertron", "-rf.txt"}

        def copy(warning=""):
            script = 'source "%s"; REPO="$1"; guest() { cat > "$REPO.tar"; }; copy_code' % CLI
            proc = subprocess.run([SYSTEM_BASH, "-c", script, "cybertron", str(repo)], env=env, capture_output=True,
                                  text=True, timeout=60)
            self.assertEqual((proc.returncode, bool(proc.stderr)), (0, bool(warning)), proc.stderr)
            self.assertIn(warning, proc.stderr)
            out = tmp / "out"
            shutil.rmtree(out, True)
            out.mkdir()
            subprocess.run(["/usr/bin/tar", "-C", str(out), "-xf", str(repo) + ".tar"], check=True)
            return {str(p.relative_to(out)) for p in out.rglob("*") if p.is_file()}

        self.assertEqual(copy(), code | {"private/notes.txt"})             # no checkout: as before
        subprocess.run(["git", "init", "-q"], cwd=str(repo), env=env, check=True)
        (repo / ".git" / "info").mkdir(exist_ok=True)
        (repo / ".git" / "info" / "exclude").write_text("private/\n")
        self.assertEqual(copy(), code)
        (repo / "vm" / "source-files.sh").unlink()                         # an older folder
        self.assertEqual(copy(warning="this older Cybertron folder cannot leave out what git ignores"),
                         (code | {"private/notes.txt"}) - {"vm/source-files.sh"})

    def test_ui_url_is_the_ipv4_literal(self):
        """Lima forwards only 127.0.0.1:<P>; `localhost` tries [::1] first, where any other
        program on the Mac could listen. No URL the launcher opens or probes says localhost."""
        text = cli_text()
        self.assertIn("ui_url() { printf 'http://127.0.0.1:%s/' \"$(port)\"; }", text)
        self.assertIn('"http://127.0.0.1:$1/api/auth"', text)
        for line in code_lines(text):
            self.assertNotIn("localhost", line)

    def test_pinned_lima_download(self):
        for name in ("LIMA_SHA256_ARM64", "LIMA_SHA256_X86_64"):
            self.assertRegex(yaml_constant(name), r"^[0-9a-f]{64}$")
        self.assertEqual(yaml_constant("LIMA_PIN_VERSION"), yaml_constant("LIMA_MIN_VERSION"))
        body = function_body(cli_text(), "lima_url")
        self.assertIn("releases/download/v%s/lima-%s-Darwin-%s.tar.gz", body)
        fetch = function_body(cli_text(), "fetch_lima")
        self.assertIn("shasum -a 256", fetch)
        self.assertIn("--proto '=https'", fetch)
        self.assertLess(fetch.index("shasum -a 256"), fetch.index("tar -C"), "verify before unpacking")

    def test_ubuntu_pins_are_well_formed(self):
        self.assertRegex(yaml_constant("UBUNTU_IMAGE_DATE"), r"^20\d{6}$")
        for name in ("UBUNTU_DIGEST_ARM64", "UBUNTU_DIGEST_AMD64"):
            self.assertRegex(yaml_constant(name), r"^sha256:[0-9a-f]{64}$")
        self.assertNotEqual(yaml_constant("UBUNTU_DIGEST_ARM64"), yaml_constant("UBUNTU_DIGEST_AMD64"))

    def test_identifiers(self):
        self.assertEqual(yaml_constant("ID_PREFIX"), "io.github.mrlazerus.cybertron")
        self.assertEqual(yaml_constant("DEFAULT_PORT"), "7717")

    def test_no_local_paths_or_names(self):
        for path in (CLI, YAML, MAC / "make-icon.sh"):
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"/Users/[A-Za-z]", path)
            self.assertNotIn("/private/tmp", text)


class TestLimaTemplate(unittest.TestCase):
    def setUp(self):
        self.text = YAML.read_text(encoding="utf-8")
        self.lines = [l for l in self.text.splitlines() if not l.lstrip().startswith("#")]
        self.body = "\n".join(self.lines)

    def test_security_keys(self):
        for needle in (
            "mounts: []", "mountInotify: false", "additionalDisks: []", "copyToHost: []",
            "  system: false\n  user: false",
            "  loadDotSSHPubKeys: false", "  forwardAgent: false", "  forwardX11: false", "  forwardX11Trusted: false",
            "    rosetta:\n      enabled: false\n      binfmt: false", "nestedVirtualization: false",
            "propagateProxyEnv: false", "upgradePackages: false", "plain: false", "networks: []",
            "networkOpts:\n  hostLoopback: false", "vmType: vz",
        ):
            self.assertIn(needle, self.body)
        self.assertRegex(self.body, r'user:\n  name: grid\n  comment: "Cybertron"')
        self.assertNotIn("timezone:", self.body)

    def test_minimum_lima_version(self):
        match = re.search(r'^minimumLimaVersion: "(\d+)\.(\d+)\.(\d+)"$', self.body, flags=re.M)
        self.assertIsNotNone(match)
        self.assertGreaterEqual(tuple(int(x) for x in match.groups()), (2, 3, 0))

    def test_port_forwards(self):
        forwards = self.body.split("portForwards:\n", 1)[1]
        entries = [e for e in re.split(r"^- ", forwards, flags=re.M) if e.strip()]
        active = [e for e in entries if "ignore: true" not in e]
        ignored = [e for e in entries if "ignore: true" in e]
        self.assertEqual(len(active), 1, active)
        self.assertIn("guestPort: @PORT@", active[0])
        self.assertIn("hostPort: @PORT@", active[0])
        self.assertIn('hostIP: "127.0.0.1"', active[0])
        self.assertIn("proto: tcp", active[0])
        self.assertEqual(len(ignored), 2)
        self.assertEqual({re.search(r'guestIP: "([^"]+)"', e).group(1) for e in ignored}, {"0.0.0.0", "127.0.0.1"})
        for entry in ignored:
            self.assertIn("guestPortRange: [1, 65535]", entry)
            self.assertIn("proto: any", entry)
        self.assertIn("guestIPMustBeZero: false", ignored[0])

    def test_placeholders_match_renderer(self):
        placeholders = set(re.findall(r"@([A-Z_]+)@", self.text))
        self.assertEqual(placeholders, {"ARCH", "IMAGE_URL", "IMAGE_DIGEST", "IMAGE_FALLBACK", "CPUS", "MEMORY", "DISK", "PORT"})
        render = function_body(cli_text(), "render_yaml")
        for name in placeholders:
            self.assertIn("s|@%s@|" % name, render)

    def test_image_pin_agrees_with_lima_template(self):
        """The dated URL in the renderer uses the date constant; when Lima's own template is
        installed (Homebrew), its pinned digests must match ours."""
        self.assertIn("release-%s/ubuntu-24.04-server-cloudimg-%s.img",
                      function_body(cli_text(), "image_url"))
        self.assertIn('"$UBUNTU_IMAGE_DATE" "$iarch"', function_body(cli_text(), "image_url"))
        self.assertIn('url="$(image_url)"', function_body(cli_text(), "render_yaml"))
        for prefix in ("/opt/homebrew", "/usr/local"):
            template = Path(prefix) / "share/lima/templates/_images/ubuntu-24.04.yaml"
            if not template.exists():
                continue
            lima = template.read_text()
            date = yaml_constant("UBUNTU_IMAGE_DATE")
            for arch, name in (("arm64", "UBUNTU_DIGEST_ARM64"), ("amd64", "UBUNTU_DIGEST_AMD64")):
                url = "release-%s/ubuntu-24.04-server-cloudimg-%s.img" % (date, arch)
                if url not in lima:
                    self.skipTest("installed Lima pins another Ubuntu image; refresh the constants with the Lima pin")
                block = lima.split(url, 1)[1].split("- location", 1)[0]
                self.assertIn(yaml_constant(name), block)

    def test_lf_and_ascii(self):
        data = YAML.read_bytes()
        self.assertNotIn(b"\r\n", data)
        data.decode("ascii")


STUB_LIMACTL = textwrap.dedent("""\
    #!/bin/bash
    # Test double for limactl: answers list/--version, records every other call.
    echo "$*" >> "$STUB_LOG"
    case "$1" in
        --version) echo "limactl version ${STUB_VERSION:-2.3.0}"; exit 0 ;;
        list)
            case "$*" in
                *Status*) echo "${STUB_STATE:-Stopped}" ;;
                *CPUs*) echo "4 6442450944 21474836480" ;;
                *PortForwards*) echo "${STUB_PORT:-7717}" ;;
            esac
            exit 0 ;;
        start) [ -n "${STUB_FAIL_START:-}" ] && exit 1 ;;
        shell)
            case "$*" in
                *" ss "*) printf '%s\n' "${STUB_SS:-}" ;;
                *" curl "*) printf '%s' "${STUB_CURL:-}" ;;
                *" cat /opt/cybertron/VERSION.json") [ -n "${STUB_RECORD:-}" ] || exit 1; printf '%s\n' "$STUB_RECORD" ;;
                *) cat > /dev/null ;;
            esac ;;
    esac
    exit 0
""")


@unittest.skipUnless(BASH, "bash not available")
class TestCliDry(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.bin = Path(self.tmp.name) / "bin"
        self.bin.mkdir()
        stub = self.bin / "limactl"
        stub.write_text(STUB_LIMACTL)
        stub.chmod(0o755)
        self.log = Path(self.tmp.name) / "calls.log"
        self.ct_home = self.home / ".cybertron-test"

    def tearDown(self):
        self.tmp.cleanup()

    def env(self, **extra):
        env = {
            "HOME": str(self.home),
            "PATH": "%s:/usr/bin:/bin:/usr/sbin:/sbin" % self.bin,
            "CYBERTRON_HOME": str(self.ct_home),
            "STUB_LOG": str(self.log),
            "CYBERTRON_NO_OPEN": "1",
            "CYBERTRON_LIMA_FALLBACKS": "",      # never fall back to a real Homebrew Lima
            "CYBERTRON_NO_HELPER": "1",          # leave no background process behind
            "CYBERTRON_SECURITY": "/usr/bin/false",     # and never reach a real keychain (test_mac_secrets.py)
        }
        env.update(extra)
        return env

    def run_cli(self, *args, **extra):
        return subprocess.run([SYSTEM_BASH, str(CLI)] + list(args), env=self.env(**extra), capture_output=True,
                              text=True, stdin=subprocess.DEVNULL, timeout=60)

    def fake_install(self, port=7717):
        inst = self.ct_home / "lima" / "cybertron"
        inst.mkdir(parents=True)
        (inst / "lima.yaml").write_text("# Cybertron grid VM (stub)\n")
        (self.ct_home / "config").write_text("PORT=%d\nLIMACTL=%s\nVERSION=0.0.0\nINSTALLED_AT=2026-01-01T00:00:00Z\n"
                                             % (port, self.bin / "limactl"))

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_usage_errors(self):
        self.assertEqual(self.run_cli("frobnicate").returncode, 2)
        self.assertEqual(self.run_cli("install", "--bogus").returncode, 2)
        self.assertEqual(self.run_cli("install", "--port", "abc").returncode, 2)
        self.assertEqual(self.run_cli("install", "--auth", "maybe").returncode, 2)
        self.fake_install()
        self.assertEqual(self.run_cli("resources", "--cpus", "two").returncode, 2)
        self.assertEqual(self.run_cli("resources", "--programs", "3").returncode, 2)
        self.assertEqual(self.run_cli("autostart", "sideways").returncode, 2)

    def test_help_and_version(self):
        proc = self.run_cli("help")
        self.assertEqual(proc.returncode, 0)
        for word in ("install", "start", "stop", "restart", "status", "open", "upgrade", "resources",
                     "autostart", "logs", "shell", "uninstall", "local-llm", "gpu", "Exit codes"):
            self.assertIn(word, proc.stdout)
        self.assertIn("Lima pin", self.run_cli("version").stdout)

    def test_not_installed(self):
        for args in (("start",), ("stop",), ("status",), ("resources",), ("upgrade",), ("shell", "true")):
            proc = self.run_cli(*args)
            self.assertEqual(proc.returncode, 6, "%s: %s" % (args, proc.stderr))
        self.assertIn('"installed": false', self.run_cli("status", "--json").stdout)
        proc = self.run_cli("uninstall", "--yes")
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(self.ct_home.exists())

    RECORD = ('{"schema": 1, "edition": "mac", "version": "0.3.0", "commit": "0123456789abcdef",\n'
              ' "source": "release", "installed_at": "2027-01-01T00:00:00Z", "released_at": null,\n'
              ' "launcher": {"kind": "mac", "version": "0.2.0"}}')

    def ui_answers(self, yes):
        stub = self.bin / "curl"
        stub.write_text("#!/bin/sh\nexit %d\n" % (0 if yes else 7))
        stub.chmod(0o755)

    def test_status_tells_the_grid_and_the_launcher_apart(self):
        """An upgrade in the web UI changes the grid, and this Mac does not hear about it."""
        self.fake_install()
        self.ui_answers(True)
        running = {"STUB_STATE": "Running", "STUB_RECORD": self.RECORD}
        text = self.run_cli("status", **running).stdout
        self.assertRegex(text, r"(?m)^  Grid: +version 0\.3\.0$")
        self.assertRegex(text, r"(?m)^  Launcher: +version 0\.0\.0 \(on this Mac\)$")
        found = json.loads(self.run_cli("status", "--json", **running).stdout)
        self.assertEqual((found["grid_version"], found["version"]), ("0.3.0", "0.0.0"))
        # a grid from before the record, a damaged record, and a VM that is off
        for extra, words in (({"STUB_STATE": "Running"}, "version not recorded"),
                             ({"STUB_STATE": "Running", "STUB_RECORD": '{"edition": "mac", "version": "\x1b[2J"}'},
                              "version not recorded"),
                             ({"STUB_RECORD": self.RECORD}, "version shown while the VM runs")):
            with self.subTest(words=words, extra=extra):
                proc = self.run_cli("status", **extra)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertRegex(proc.stdout, r"(?m)^  Grid: +" + words + "$")
                self.assertNotIn("\x1b", proc.stdout)
                self.assertIsNone(json.loads(self.run_cli("status", "--json", **extra).stdout)["grid_version"])
        # a VM that is off or does not answer is not asked: that could take for ever
        for up, extra, words in ((True, {"STUB_RECORD": self.RECORD}, "version shown while the VM runs"),
                                 (False, running, "version not known while the UI does not answer")):
            with self.subTest(words=words):
                self.ui_answers(up)
                self.log.unlink()
                self.assertRegex(self.run_cli("status", **extra).stdout, r"(?m)^  Grid: +" + words + "$")
                self.assertFalse([call for call in self.calls() if call.startswith("shell")])

    def test_status_reads_the_record_that_provision_sh_writes(self):
        """The launcher looks for the words of version_record_write in vm/provision.sh."""
        body = function_body((REPO / "vm" / "provision.sh").read_text(), "version_record_write")
        written = re.search(r"printf '(\{\"schema\": 1, .*?)\\n'", body).group(1)
        self.assertEqual(written.count("%s"), 3)
        self.fake_install()
        self.ui_answers(True)
        record = written % ("mac", "1.22.333", "unknown")
        found = self.run_cli("status", "--json", STUB_STATE="Running", STUB_RECORD=record).stdout
        self.assertEqual(json.loads(found)["grid_version"], "1.22.333")

    def test_guard_rails_refuse_without_editing(self):
        self.fake_install()
        cases = (("--cpus", "0"), ("--cpus", "100000"), ("--memory", "9999"), ("--memory", "1"),
                 ("--disk", "10"))
        for flag, value in cases:
            proc = self.run_cli("resources", flag, value, "--yes")
            self.assertEqual(proc.returncode, 8, "%s %s: %s" % (flag, value, proc.stderr))
        # --force does not lift the hard rails
        self.assertEqual(self.run_cli("resources", "--memory", "9999", "--force", "--yes").returncode, 8)
        self.assertEqual(self.run_cli("resources", "--disk", "5", "--force", "--yes").returncode, 8)
        self.assertIn("can only grow", self.run_cli("resources", "--disk", "10").stderr)
        self.assertFalse([c for c in self.calls() if c.startswith("edit")])

    def test_resize_stopped_vm_edits_only_changed_values(self):
        self.fake_install()
        proc = self.run_cli("resources", "--cpus", "2", "--disk", "24", "--yes")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        edits = [c for c in self.calls() if c.startswith("edit")]
        self.assertEqual(edits, ["edit --tty=false --cpus 2 --disk 24 cybertron"])
        self.assertFalse([c for c in self.calls() if c.startswith(("stop", "start"))])

    def test_resize_running_vm_needs_confirmation(self):
        self.fake_install()
        proc = self.run_cli("resources", "--cpus", "2", STUB_STATE="Running")
        self.assertEqual(proc.returncode, 130)
        self.assertIn("--yes", proc.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith("edit")])

    def test_suggest(self):
        self.fake_install()
        proc = self.run_cli("resources", "--suggest", "--programs", "4")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertRegex(proc.stdout, r"memory 6 GB, disk 32 GB")

    def test_old_lima_is_refused(self):
        self.fake_install()
        (self.ct_home / "config").write_text("PORT=7717\nINSTALLED_AT=2026-01-01T00:00:00Z\n")
        proc = self.run_cli("start", STUB_VERSION="2.2.9")
        self.assertEqual(proc.returncode, 3, proc.stderr)

    @unittest.skipUnless(IS_MAC and shutil.which("plutil"), "plutil is macOS only")
    def test_launch_agent_plist(self):
        self.fake_install()
        proc = self.run_cli("autostart", "on", "--no-load")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        plists = list((self.ct_home / "LaunchAgents").glob("*.plist"))
        self.assertEqual(len(plists), 1)
        self.assertFalse((self.home / "Library").exists(), "a custom home must not touch ~/Library")
        lint = subprocess.run(["plutil", "-lint", str(plists[0])], capture_output=True, text=True)
        self.assertEqual(lint.returncode, 0, lint.stdout)
        data = plistlib.loads(plists[0].read_bytes())
        self.assertEqual(data["Label"], "io.github.mrlazerus.cybertron.grid.cybertron-test")
        self.assertEqual(data["ProgramArguments"][0], "/bin/bash")
        self.assertEqual(data["ProgramArguments"][2:], ["start", "--no-open", "--quiet"])
        self.assertTrue(data["RunAtLoad"])
        self.assertTrue(data["AbandonProcessGroup"])
        self.assertNotIn("KeepAlive", data)
        self.assertEqual(data["EnvironmentVariables"], {"CYBERTRON_HOME": str(self.ct_home)})
        self.assertIn("on", self.run_cli("autostart", "status").stdout)
        self.assertEqual(self.run_cli("autostart", "off").returncode, 0)
        self.assertEqual(list((self.ct_home / "LaunchAgents").glob("*.plist")), [])

    @unittest.skipUnless(IS_MAC and shutil.which("plutil"), "plutil is macOS only")
    def test_app_bundle(self):
        bundle = Path(self.tmp.name) / "Cybertron.app"
        script = 'source "%s"; write_app_files "%s" "1.2.3"' % (CLI, bundle)
        proc = subprocess.run([SYSTEM_BASH, "-c", script], env=self.env(), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        info = bundle / "Contents" / "Info.plist"
        self.assertEqual(subprocess.run(["plutil", "-lint", str(info)], capture_output=True).returncode, 0)
        data = plistlib.loads(info.read_bytes())
        self.assertEqual(data["CFBundleIdentifier"], "io.github.mrlazerus.cybertron.launcher.cybertron-test")
        self.assertEqual(data["CFBundleExecutable"], "Cybertron")
        self.assertEqual(data["CFBundleIconFile"], "cybertron")
        self.assertEqual(data["CFBundleShortVersionString"], "1.2.3")
        self.assertTrue(data["LSUIElement"])
        main = bundle / "Contents" / "MacOS" / "Cybertron"
        self.assertTrue(main.stat().st_mode & stat.S_IXUSR)
        text = main.read_text()
        self.assertIn("start --quiet", text)
        self.assertIn("CYBERTRON_HOME=%s" % self.ct_home, text)
        self.assertEqual(subprocess.run([SYSTEM_BASH, "-n", str(main)]).returncode, 0)

    def test_open_prefers_an_app_window(self):
        proc = self.run_cli("open", "--print")
        self.assertEqual(proc.returncode, 0)
        self.assertTrue(proc.stdout.startswith("open "))
        self.assertIn("http://127.0.0.1:7717/", proc.stdout)
        self.assertNotIn("localhost", proc.stdout)

    def test_download_with_wrong_checksum_installs_nothing(self):
        fake = Path(self.tmp.name) / "lima.tar.gz"
        fake.write_bytes(b"not lima")
        dest = Path(self.tmp.name) / "dist"
        proc = self.run_cli("fetch-lima", str(dest), CYBERTRON_LIMA_URL=fake.as_uri())
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertIn("does not match its pinned checksum", proc.stderr)
        self.assertFalse(dest.exists())
        self.assertEqual([p.name for p in Path(self.tmp.name).iterdir() if p.name.startswith(".lima-download")], [])

    def test_uninstall_refuses_a_foreign_folder(self):
        foreign = self.home / "Documents"
        foreign.mkdir()
        (foreign / "keep.txt").write_text("x")
        proc = self.run_cli("uninstall", "--yes", CYBERTRON_HOME=str(foreign))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue((foreign / "keep.txt").exists())
        proc = self.run_cli("uninstall", "--yes", CYBERTRON_HOME=str(self.home))
        self.assertEqual(proc.returncode, 1)

    def test_uninstall_keep_vm_keeps_only_the_vm(self):
        self.fake_install()
        (self.ct_home / "bin").mkdir()
        (self.ct_home / "bin" / "cybertron").write_text("#")
        proc = self.run_cli("uninstall", "--keep-vm", "--yes")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((self.ct_home / "lima" / "cybertron" / "lima.yaml").exists())
        self.assertFalse((self.ct_home / "bin").exists())
        self.assertFalse((self.ct_home / "config").exists())
        self.assertFalse([c for c in self.calls() if c.startswith("delete")])
        proc = self.run_cli("uninstall", "--yes")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("delete --force cybertron", self.calls())
        self.assertFalse(self.ct_home.exists())

    def test_uninstall_deletes_only_a_cybertron_folder(self):
        """A mistyped CYBERTRON_HOME is refused: a folder with a `config` file or a `bin/`
        is not enough, and neither $HOME (however it is spelled) nor a parent of it is ever
        deleted, even when it carries a marker."""
        ssh = self.home / ".ssh"
        ssh.mkdir()
        (ssh / "config").write_text("Host *\n")
        (ssh / "id_test").write_text("key")
        local = self.home / ".local"
        (local / "bin").mkdir(parents=True)
        (local / "share" / "important").mkdir(parents=True)
        (local / "share" / "important" / "file").write_text("x")
        (self.home / "bin").mkdir()
        (self.home / "keep.txt").write_text("x")
        for target in (ssh, local, "%s///" % self.home, "%s/./" % self.home, "%s/x/.." % self.home,
                       self.home, self.home.parent):
            proc = self.run_cli("uninstall", "--yes", CYBERTRON_HOME=str(target))
            self.assertIn(proc.returncode, (1, 2), "%s: %s" % (target, proc.stdout))
            for path in (ssh / "id_test", local / "share" / "important" / "file", self.home / "keep.txt"):
                self.assertTrue(path.exists(), "%s deleted %s" % (target, path))
        # a marker does not make $HOME deletable
        (self.home / ".cybertron-home").write_text("x")
        self.assertEqual(self.run_cli("uninstall", "--yes", CYBERTRON_HOME="%s//" % self.home).returncode, 1)
        self.assertTrue((self.home / "keep.txt").exists())
        # the launcher's own folder: by its marker
        mine = self.home / ".cybertron-other"
        (mine / "bin").mkdir(parents=True)
        (mine / ".cybertron-home").write_text("x")
        self.assertEqual(self.run_cli("uninstall", "--yes", CYBERTRON_HOME=str(mine)).returncode, 0)
        self.assertFalse(mine.exists())

    def test_install_refuses_a_foreign_folder(self):
        foreign = self.home / "project"
        (foreign / "bin").mkdir(parents=True)
        proc = self.run_cli("install", "--no-open", "--yes", CYBERTRON_HOME=str(foreign))
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("not a Cybertron folder", proc.stderr)
        self.assertEqual(sorted(p.name for p in foreign.iterdir()), ["bin"])

    def test_numbers_too_big_for_bash_are_usage_errors(self):
        """[ N -gt M ] fails (status 2) past 2^63, which an `if` reads as false: such values
        must never reach the guard rails, let alone `limactl edit`."""
        self.fake_install()
        for flag, value in (("--memory", "18446744073709551617"), ("--disk", "99999999999999999999"),
                            ("--cpus", "9223372036854775808"), ("--memory", "1000000"), ("--disk", "08")):
            for extra in ((), ("--force",)):
                proc = self.run_cli("resources", flag, value, "--yes", *extra)
                self.assertEqual(proc.returncode, 2, "%s %s: %s" % (flag, value, proc.stderr))
        for flag in ("--port", "--memory", "--disk", "--cpus"):
            self.assertEqual(self.run_cli("install", flag, "99999999999999999999").returncode, 2)
        self.assertEqual(self.run_cli("local-llm", "--context", "99999999999999999999").returncode, 2)
        self.assertFalse([c for c in self.calls() if c.startswith("edit")])

    def test_broken_vm_stop_force_forces_a_stop(self):
        self.fake_install()
        proc = self.run_cli("stop", STUB_STATE="Broken")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("stop --force", proc.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith("stop")])
        proc = self.run_cli("stop", "--force", STUB_STATE="Broken")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("stop --force cybertron", self.calls())
        # also without the launcher's config (after uninstall --keep-vm, or a half install)
        (self.ct_home / "config").unlink()
        self.log.unlink()
        proc = self.run_cli("stop", "--force", STUB_STATE="Broken", PATH="%s:/usr/bin:/bin" % self.bin)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("stop --force cybertron", self.calls())
        self.assertIn("stop --force", self.run_cli("start", STUB_STATE="Broken").stderr + "stop --force")
        self.assertEqual(self.run_cli("stop", STUB_STATE="Stopped").returncode, 0)

    def test_unfinished_install_says_to_run_install_again(self):
        self.fake_install()
        (self.ct_home / "config").write_text("PORT=7717\nLIMACTL=%s\n" % (self.bin / "limactl"))
        for args in (("start", "--no-open"), ("upgrade",)):
            proc = self.run_cli(*args)
            self.assertEqual(proc.returncode, 6, proc.stderr)
            self.assertIn("did not finish", proc.stderr)
            self.assertIn("bash mac/cybertron install", proc.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith("start")])

    @unittest.skipUnless(IS_MAC, "install preflight reads macOS tools")
    def test_first_install_hints_use_this_script(self):
        """Before the first install finishes there is no installed copy to point at."""
        import socket
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        busy = sock.getsockname()[1]
        try:
            proc = self.run_cli("install", "--port", str(busy), "--no-open", "--yes")
        finally:
            sock.close()
        self.assertEqual(proc.returncode, 4, proc.stderr)
        self.assertFalse((self.ct_home / "bin").exists())
        self.assertNotIn("/bin/cybertron", proc.stderr)
        self.assertIn("bash ", proc.stderr)
        self.assertIn("mac/cybertron", proc.stderr)
        self.assertIn("install --port <N>", proc.stderr)
        self.assertTrue((self.ct_home / ".cybertron-home").exists())

    @unittest.skipUnless(IS_MAC, "install preflight reads macOS tools")
    def test_reinstall_of_a_kept_vm_keeps_its_port(self):
        self.fake_install(port=7727)
        (self.ct_home / "config").unlink()        # as after uninstall --keep-vm
        proc = self.run_cli("install", "--no-open", "--yes", STUB_PORT="7727", STUB_FAIL_START="1")
        self.assertNotIn("Moving the UI", proc.stdout)
        self.assertFalse([c for c in self.calls() if c.startswith("edit")])
        self.assertIn("PORT=7727", (self.ct_home / "config").read_text())

    @unittest.skipUnless(IS_MAC, "install preflight reads macOS tools")
    def test_port_move_to_a_busy_port_touches_nothing(self):
        import socket
        self.fake_install(port=7727)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        busy = sock.getsockname()[1]
        try:
            proc = self.run_cli("install", "--port", str(busy), "--no-open", "--yes", STUB_PORT="7727",
                                STUB_STATE="Running")
        finally:
            sock.close()
        self.assertEqual(proc.returncode, 4, proc.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith(("stop", "edit", "start"))])
        self.assertIn("PORT=7727", (self.ct_home / "config").read_text())

    def test_install_log_hides_the_setup_token(self):
        """provision.sh prints the setup token in its summary; the log on the Mac never has it."""
        self.ct_home.mkdir(parents=True)
        script = ('source "%s"; OPT_QUIET=1; guest() { printf "%%s\\n" "[cybertron] done" '
                  '"  Setup token:  Zq3-Ab_9xY12kLmN0pQrStUv" "                (asked once)"; }; provision --skip-packages'
                  % CLI)
        proc = subprocess.run([SYSTEM_BASH, "-c", script], env=self.env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        log = (self.ct_home / "logs" / "install.log").read_text()
        self.assertNotIn("Zq3-Ab_9xY12kLmN0pQrStUv", log + proc.stdout + proc.stderr)
        self.assertIn("Setup token:  (hidden; it is in /etc/cybertron/setup-token inside the VM)", log)
        self.assertIn("[cybertron] done", log)
        self.assertIn('-e "$TOKEN_MASK" | tee -a "$log"', function_body(cli_text(), "provision"))

    def test_vm_logs_follow_with_a_space_in_the_home(self):
        self.ct_home = self.home / "Cybertron dev"
        self.fake_install()
        inst = self.ct_home / "lima" / "cybertron"
        for name in ("ha.stderr.log", "serial.log", "serialv.log"):
            (inst / name).write_text("x\n")
        (self.ct_home / "logs").mkdir()
        (self.ct_home / "logs" / "lima.log").write_text("x\n")
        (self.bin / "tail").write_text('#!/bin/bash\nfor a in "$@"; do echo "ARG:$a"; done\n')
        (self.bin / "tail").chmod(0o755)
        proc = self.run_cli("logs", "--vm", "-f")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        args = [line[4:] for line in proc.stdout.splitlines() if line.startswith("ARG:")]
        self.assertEqual(args, ["-n", "50", "-f", str(inst / "ha.stderr.log"), str(inst / "serial.log"),
                                str(inst / "serialv.log"), str(self.ct_home / "logs" / "lima.log")])
        # nothing there yet: a clear message, not a tail of nothing
        for f in list(inst.glob("*.log")) + [self.ct_home / "logs" / "lima.log"]:
            f.unlink()
        proc = self.run_cli("logs", "--vm", "-f")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no VM logs yet", proc.stderr)

    def fake_hostagent(self):
        """A process that looks like Lima's host agent, its pid in the instance's ha.pid."""
        agent = subprocess.Popen(["limactl hostagent --pidfile ha.pid cybertron", "60"], executable="/bin/sleep")
        self.addCleanup(agent.wait)
        self.addCleanup(agent.kill)
        (self.ct_home / "lima" / "cybertron" / "ha.pid").write_text("%d\n" % agent.pid)
        return agent

    def test_uninstall_keep_vm_without_lima_refuses_while_the_vm_runs(self):
        self.fake_install()
        (self.ct_home / "config").write_text("PORT=7717\nLIMACTL=%s\nINSTALLED_AT=x\n" % (self.bin / "gone"))
        (self.bin / "limactl").unlink()           # Lima was uninstalled meanwhile
        (self.ct_home / "bin").mkdir()
        (self.ct_home / "bin" / "cybertron").write_text("#")
        agent = self.fake_hostagent()
        proc = self.run_cli("uninstall", "--keep-vm", "--yes")
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertIn("still running", proc.stderr)
        self.assertIn("Nothing was removed", proc.stderr)
        self.assertTrue((self.ct_home / "config").exists())
        self.assertTrue((self.ct_home / "bin" / "cybertron").exists())
        # without --keep-vm it is refused as before, also before anything is removed
        proc = self.run_cli("uninstall", "--yes")
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertTrue((self.ct_home / "config").exists())
        # a pid file whose number now belongs to another process does not count
        agent.kill()
        agent.wait()
        other = subprocess.Popen(["/bin/sleep", "60"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        (self.ct_home / "lima" / "cybertron" / "ha.pid").write_text("%d\n" % other.pid)
        proc = self.run_cli("uninstall", "--keep-vm", "--yes")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue((self.ct_home / "lima" / "cybertron" / "lima.yaml").exists())
        self.assertFalse((self.ct_home / "config").exists())

    def test_uninstall_keep_vm_with_lima_stops_a_running_vm(self):
        self.fake_install()
        proc = self.run_cli("uninstall", "--keep-vm", "--yes", STUB_STATE="Running")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("stop cybertron", self.calls())

    def test_open_print_with_the_browsers_own_profile(self):
        (self.home / "Applications" / "Chromium.app").mkdir(parents=True)   # some Chromium browser is there
        self.fake_install(port=7727)
        proc = self.run_cli("open", "--print")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--args --app=http://127.0.0.1:7727/", proc.stdout)
        self.assertNotIn("--user-data-dir", proc.stdout)
        with open(self.ct_home / "config", "a") as f:
            f.write("BROWSER_PROFILE=own\n")
        proc = self.run_cli("open", "--print")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stdout.rstrip().endswith(
            "--app=http://127.0.0.1:7727/ --user-data-dir=%s/browser-profile --no-first-run --no-default-browser-check"
            % self.ct_home), proc.stdout)
        # one argument each, also with a space in the path
        script = 'source "%s"; open_command http://127.0.0.1:7727/' % CLI
        spaced = self.home / "Cybertron dev"
        spaced.mkdir()
        (spaced / "config").write_text("BROWSER_PROFILE=own\n")
        out = subprocess.run([SYSTEM_BASH, "-c", script], env=self.env(CYBERTRON_HOME=str(spaced)),
                             capture_output=True, text=True).stdout.splitlines()
        self.assertIn("--user-data-dir=%s/browser-profile" % spaced, out)
        self.assertEqual(self.run_cli("install", "--browser-profile", "mine").returncode, 2)

    def test_uninstall_removes_the_browser_profile(self):
        for keep in (True, False):
            self.fake_install()
            (self.ct_home / "browser-profile" / "Default").mkdir(parents=True)
            args = ("uninstall", "--keep-vm", "--yes") if keep else ("uninstall", "--yes")
            proc = self.run_cli(*args)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse((self.ct_home / "browser-profile").exists())
            if keep:
                shutil.rmtree(self.ct_home)

    @unittest.skipUnless(IS_MAC, "install preflight reads macOS tools")
    def test_install_remembers_the_browser_profile(self):
        self.fake_install(port=7727)
        (self.ct_home / "browser-profile").mkdir()
        proc = self.run_cli("install", "--browser-profile", "own", "--no-open", "--yes", STUB_PORT="7727",
                            STUB_FAIL_START="1")
        self.assertIn("BROWSER_PROFILE=own", (self.ct_home / "config").read_text(), proc.stderr)
        self.assertTrue((self.ct_home / "browser-profile").exists())
        self.run_cli("install", "--no-open", "--yes", STUB_PORT="7727", STUB_FAIL_START="1")
        self.assertIn("BROWSER_PROFILE=own", (self.ct_home / "config").read_text())
        self.run_cli("install", "--browser-profile", "shared", "--no-open", "--yes", STUB_PORT="7727",
                     STUB_FAIL_START="1")
        self.assertIn("BROWSER_PROFILE=shared", (self.ct_home / "config").read_text())
        self.assertFalse((self.ct_home / "browser-profile").exists())

    def test_relative_home_is_rejected(self):
        self.assertEqual(self.run_cli("status", CYBERTRON_HOME="relative/dir").returncode, 2)


@unittest.skipUnless(BASH, "bash not available")
class TestVersionOptions(unittest.TestCase):
    """What install and upgrade tell provision.sh about versions: the commit, this launcher, and
    --allow-downgrade only when the user gave it. An older provision.sh gets none of it."""

    SHA = "0123456789abcdef0123456789abcdef01234567"
    NEW = "        --source-commit) a ;;\n        --launcher) b ;;\n        --allow-downgrade) c ;;\n"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name).resolve()
        self.bin = root / "bin"
        self.bin.mkdir()
        (self.bin / "limactl").write_text(STUB_LIMACTL)
        (self.bin / "limactl").chmod(0o755)
        self.log = root / "calls.log"
        self.ct_home = root / "home" / ".cybertron-test"
        inst = self.ct_home / "lima" / "cybertron"
        inst.mkdir(parents=True)
        (inst / "lima.yaml").write_text("# stub\n")
        (self.ct_home / "config").write_text("PORT=7717\nLIMACTL=%s\nVERSION=0.0.0\nINSTALLED_AT=x\n" % (self.bin / "limactl"))
        self.repo = root / "Cybertron folder"
        (self.repo / "vm").mkdir(parents=True)
        (self.repo / "server" / "cybertron").mkdir(parents=True)
        (self.repo / "server" / "cybertron" / "__init__.py").write_text('__version__ = "0.4.2"\n')
        (self.repo / "vm" / "provision.sh").write_text(self.NEW)

    def stub(self, name, text):
        (self.bin / name).write_text("#!/bin/bash\n" + text + "\n")
        (self.bin / name).chmod(0o755)

    def stub_git(self, head=SHA, changes="", status=0):
        (self.repo / ".git").mkdir(exist_ok=True)
        self.stub("git", 'case "$*" in *rev-parse*) echo "%s" ;; *status*) printf "%%s" "%s"; exit %d ;; esac'
                  % (head, changes, status))

    def run_script(self, script, path=None):
        env = {"HOME": str(self.ct_home.parent), "PATH": path or "%s:/usr/bin:/bin:/usr/sbin:/sbin" % self.bin,
               "CYBERTRON_HOME": str(self.ct_home), "STUB_LOG": str(self.log), "STUB_STATE": "Running", "CLI": str(CLI),
               "CYBERTRON_NO_OPEN": "1", "CYBERTRON_LIMA_FALLBACKS": "", "CYBERTRON_NO_HELPER": "1",
               "REPO_DIR": str(self.repo), "CYBERTRON_SECURITY": "/usr/bin/false"}
        return subprocess.run([SYSTEM_BASH, "-c", 'source "$CLI"; ' + script], env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=60)

    def version_args(self, allow=0):
        proc = self.run_script('REPO="$REPO_DIR"; version_args %d; '
                               'printf "%%s\\n" ${VERSION_ARGS[@]+"${VERSION_ARGS[@]}"}' % allow)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.split(), proc.stderr

    def provision_calls(self):
        calls = self.log.read_text().splitlines() if self.log.exists() else []
        return [c.split("provision.sh ", 1)[1] for c in calls if "vm/provision.sh " in c]

    def test_commit_and_launcher_are_passed(self):
        self.stub_git()
        self.assertEqual(self.version_args(), (["--source-commit", self.SHA, "--launcher", "mac:0.4.2"], ""))
        self.stub_git(changes=" M vm/gridctl")
        self.assertEqual(self.version_args()[0][1], self.SHA + "-dirty")

    def test_no_commit_when_it_cannot_be_told(self):
        launcher = ["--launcher", "mac:0.4.2"]
        self.stub_git(status=128)                  # a commit, but not whether the files still are it
        self.assertEqual(self.version_args(), (launcher, ""))
        self.stub_git(head="HEAD")
        self.assertEqual(self.version_args(), (launcher, ""))
        self.stub("git", "echo 'fatal: not a git repository' >&2; exit 128")
        self.assertEqual(self.version_args(), (launcher, ""))
        shutil.rmtree(self.repo / ".git")          # a downloaded ZIP: git is not even asked
        self.stub("git", 'echo called >> "$STUB_LOG.git"; echo %s' % self.SHA)
        self.assertEqual(self.version_args(), (launcher, ""))
        self.assertFalse(Path(str(self.log) + ".git").exists())

    @unittest.skipUnless(IS_MAC and os.path.exists("/usr/bin/git"), "the /usr/bin/git stub is macOS only")
    def test_apples_git_stub_never_opens_a_dialog(self):
        """Without the command line tools, running /usr/bin/git opens an installation dialog."""
        path = "%s:/usr/bin:/bin:/usr/sbin:/sbin" % self.bin
        for code, expected in ((2, "no"), (0, "yes")):
            self.stub("xcode-select", "exit %d" % code)
            proc = self.run_script("command -v git; have_git && echo yes || echo no", path=path)
            self.assertEqual(proc.stdout.split(), ["/usr/bin/git", expected])

    def test_allow_downgrade_only_on_request(self):
        self.assertEqual(self.version_args(1)[0], ["--launcher", "mac:0.4.2", "--allow-downgrade"])
        for name in ("cmd_install", "cmd_upgrade"):
            body = function_body(cli_text(), name)
            self.assertEqual(len(re.findall(r"(?m)^ *--allow-downgrade\) \w+=1; shift ;;$", body)), 1, name)
            self.assertNotRegex(body, r"\+=\([^)]*--allow-downgrade")        # never added by itself
            self.assertIn('${VERSION_ARGS[@]+"${VERSION_ARGS[@]}"}', body)
            self.assertLess(body.index("copy_code"), body.index("version_args"))
            self.assertLess(body.index("version_args"), body.index("    provision "))

    def test_an_older_provision_sh_gets_no_new_option(self):
        self.stub_git()
        # the words in a comment do not count, only the option itself
        (self.repo / "vm" / "provision.sh").write_text("# --launcher --source-commit --allow-downgrade\n--port) ;;\n")
        self.assertEqual(self.version_args(), ([], ""))
        args, warning = self.version_args(1)
        self.assertEqual(args, [])
        self.assertIn("before the downgrade check", warning)

    def test_the_real_provision_sh_has_the_options(self):
        text = (REPO / "vm" / "provision.sh").read_text()
        for option in ("--source-commit", "--launcher", "--allow-downgrade"):
            self.assertIn("        %s)" % option, text)

    def upgrade(self, *args):
        # the Mac side after provisioning is not under test here
        return self.run_script('find_repo() { REPO="$REPO_DIR"; }; wait_ui() { return 0; }; install_cli() { :; }; '
                               'install_app() { :; }; cmd_upgrade %s' % " ".join(args))

    def test_upgrade_passes_them_to_the_vm(self):
        self.stub_git()
        proc = self.upgrade("--fast")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = self.upgrade("--allow-downgrade")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        common = "--bind 127.0.0.1 --port 7717"
        version = "--source-commit %s --launcher mac:0.4.2" % self.SHA
        self.assertEqual(self.provision_calls(), ["%s --skip-packages %s" % (common, version),
                                                  "%s %s --allow-downgrade" % (common, version)])

    def test_upgrade_with_an_older_folder_works_as_before(self):
        self.stub_git()
        (self.repo / "vm" / "provision.sh").write_text("--port) ;;\n")
        proc = self.upgrade()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.provision_calls(), ["--bind 127.0.0.1 --port 7717"])

    def test_a_refused_downgrade_shows_the_reason_and_changes_nothing_on_the_mac(self):
        (self.bin / "limactl").write_text(STUB_LIMACTL.replace(
            '*) cat > /dev/null ;;',
            '*vm/provision.sh*) echo "[cybertron] ERROR: This Cybertron folder has version 0.4.2, but the newer '
            'version 0.5.0 is installed."; exit 1 ;;\n            *) cat > /dev/null ;;'))
        before = (self.ct_home / "config").read_text()
        proc = self.run_script('find_repo() { REPO="$REPO_DIR"; }; install_cli() { echo INSTALLED; }; '
                               'install_app() { echo INSTALLED; }; cmd_upgrade')
        self.assertEqual(proc.returncode, 5, proc.stderr)
        self.assertIn("the newer version 0.5.0 is installed", proc.stderr)
        self.assertNotIn("INSTALLED", proc.stdout)
        self.assertEqual((self.ct_home / "config").read_text(), before)

    def install(self, *args, first=""):
        # this Mac and the Mac side after provisioning are not under test here
        return self.run_script('find_repo() { REPO="$REPO_DIR"; }; preflight() { :; }; check_port() { :; }; safe_home() { :; }; '
                               'wait_ui() { return 0; }; install_cli() { echo INSTALLED; }; install_app() { echo INSTALLED; }; '
                               'guest_auth_mode() { echo none; }; print_summary() { :; }; llm_offer() { :; }; '
                               '%s cmd_install %s' % (first, " ".join(args)))

    def config(self, key):
        found = [line.split("=", 1)[1] for line in (self.ct_home / "config").read_text().splitlines()
                 if line.startswith(key + "=")]
        return found[-1] if found else None

    def test_install_refuses_a_known_downgrade_before_it_touches_the_vm(self):
        """A move to another port restarts the VM before provision.sh can refuse anything."""
        config = (self.ct_home / "config").read_text().replace("VERSION=0.0.0", "VERSION=0.5.0")
        (self.ct_home / "config").write_text(config)
        proc = self.install("--port", "7727")
        self.assertEqual(proc.returncode, 5, proc.stderr)
        for needle in ("0.4.2", "0.5.0", "--allow-downgrade", "was not changed"):
            self.assertIn(needle, proc.stderr)
        self.assertEqual((self.ct_home / "config").read_text(), config)
        for call in self.log.read_text().splitlines():
            self.assertIn(call.split()[0], ("--version", "list"), call)
        # asked for: the port moves, and provision.sh gets the option
        proc = self.install("--port", "7727", "--allow-downgrade")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.provision_calls(), ["--bind 127.0.0.1 --port 7727 --launcher mac:0.4.2 --allow-downgrade"])
        self.assertEqual((self.config("PORT"), self.config("VERSION"), self.config("REPO")), ("7727", "0.4.2", str(self.repo)))

    def test_install_leaves_every_other_case_to_provision_sh(self):
        for version in ("0.4.2", "0.4.1", "unknown", ""):
            config = (self.ct_home / "config").read_text()
            (self.ct_home / "config").write_text("PORT=7717\nLIMACTL=%s\nVERSION=%s\n" % (self.bin / "limactl", version))
            self.assertEqual(self.install().returncode, 0, version)
            (self.ct_home / "config").write_text(config)
        # an older folder whose provision.sh does not check either
        (self.ct_home / "config").write_text("PORT=7717\nLIMACTL=%s\nVERSION=0.5.0\n" % (self.bin / "limactl"))
        (self.repo / "vm" / "provision.sh").write_text("--port) ;;\n")
        self.assertEqual(self.install().returncode, 0)
        self.assertEqual(len(self.provision_calls()), 5)

    def test_the_version_is_known_as_soon_as_it_is_installed(self):
        """A run that fails after provisioning must not leave the old version in the config: the next
        install would compare with a version that is not there any more."""
        no_ui = "wait_ui() { return 1; };"
        config = (self.ct_home / "config").read_text()
        (self.ct_home / "config").write_text(config.replace("VERSION=0.0.0", "VERSION=0.5.0"))
        self.assertEqual(self.install("--allow-downgrade", first=no_ui).returncode, 7)
        self.assertEqual((self.config("VERSION"), self.config("REPO")), ("0.4.2", str(self.repo)))
        self.assertEqual(self.install().returncode, 0)             # the same folder again: no downgrade
        # upgrade: the same
        (self.ct_home / "config").write_text(config)
        proc = self.run_script('find_repo() { REPO="$REPO_DIR"; }; %s install_cli() { echo INSTALLED; }; cmd_upgrade' % no_ui)
        self.assertEqual(proc.returncode, 7, proc.stderr)
        self.assertNotIn("INSTALLED", proc.stdout)
        self.assertEqual((self.config("VERSION"), self.config("REPO")), ("0.4.2", str(self.repo)))

    def test_the_version_of_a_deleted_vm_does_not_count(self):
        config = (self.ct_home / "config").read_text().replace("VERSION=0.0.0", "VERSION=0.5.0")
        (self.ct_home / "config").write_text(config)
        gone = "vm_state() { echo Absent; }; render_yaml() { :; }; create_vm() { :; }; provision() { exit 5; };"
        self.assertEqual(self.install(first=gone).returncode, 5)   # a new VM, but provisioning fails
        self.assertIsNone(self.config("VERSION") or None)
        proc = self.install()                                      # the second try finds that VM
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.config("VERSION"), "0.4.2")

    def test_a_folder_that_provision_sh_refuses_is_not_remembered(self):
        (self.bin / "limactl").write_text(STUB_LIMACTL.replace(
            '*) cat > /dev/null ;;', '*vm/provision.sh*) echo "[cybertron] ERROR: older"; exit 1 ;;\n'
            '            *) cat > /dev/null ;;'))
        with (self.ct_home / "config").open("a") as handle:
            handle.write("REPO=/the/newer/folder\n")
        proc = self.install()
        self.assertEqual(proc.returncode, 5, proc.stderr)
        self.assertNotIn("INSTALLED", proc.stdout)
        self.assertEqual((self.config("REPO"), self.config("VERSION")), ("/the/newer/folder", "0.0.0"))

    def test_versions_are_compared_as_in_provision_sh(self):
        provision = (REPO / "vm" / "provision.sh").read_text()
        self.assertEqual(function_body(cli_text(), "version_older"), function_body(provision, "version_older"))

    def test_help_names_the_option(self):
        text = self.run_script("cmd_help").stdout
        self.assertEqual(text.count("[--allow-downgrade]"), 2)     # install and upgrade
        self.assertIn("Do not change", text)


@unittest.skipUnless(shutil.which("shellcheck"), "shellcheck not installed")
class TestShellcheck(unittest.TestCase):
    def test_shellcheck(self):
        proc = subprocess.run(["shellcheck", "-s", "bash", "-S", "warning", str(CLI), str(MAC / "make-icon.sh")],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout)


class TestIcon(unittest.TestCase):
    def test_icns_committed(self):
        data = (MAC / "cybertron.icns").read_bytes()
        self.assertEqual(data[:4], b"icns")
        self.assertEqual(int.from_bytes(data[4:8], "big"), len(data))
        self.assertIn(b"ic10", data)       # the 1024 px (512@2x) entry


STUB_LIMA_DL = textwrap.dedent("""\
    #!/bin/bash
    # limactl whose image download fails (like a network that stalls Go's TLS) unless the
    # definition points at a local file.
    echo "$*" >> "$STUB_LOG"
    case "$1" in
        --version) echo "limactl version 2.3.0" ;;
        validate|delete) ;;
        start)
            yaml="${@: -1}"
            grep -o 'location: "[^"]*"' "$yaml" | head -n 1 >> "$STUB_LOG"
            if grep -o 'location: "[^"]*"' "$yaml" | head -n 1 | grep -q https && [ -n "${STUB_FAIL_START:-}" ]; then
                echo "level=fatal msg=\\"${STUB_FAIL_START}\\"" >&2; exit 1
            fi ;;
    esac
    exit 0
""")

STUB_CURL = textwrap.dedent("""\
    #!/bin/bash
    # curl that "downloads" STUB_IMAGE_TEXT into the -o file.
    echo "curl $*" >> "$STUB_LOG"
    out=""
    while [ $# -gt 0 ]; do [ "$1" = "-o" ] && { out="$2"; shift; }; shift; done
    [ -n "${STUB_CURL_FAIL:-}" ] && exit 22
    printf '%s' "${STUB_IMAGE_TEXT:-image}" > "$out"
""")


@unittest.skipUnless(BASH, "bash not available")
class TestImageFallback(unittest.TestCase):
    """Lima cannot download the Ubuntu image, curl can: the VM is created from curl's copy."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.bin = root / "bin"; self.bin.mkdir()
        for name, text in (("limactl", STUB_LIMA_DL), ("curl", STUB_CURL)):
            (self.bin / name).write_text(text); (self.bin / name).chmod(0o755)
        self.ct_home = root / "home" / ".cybertron-test"; self.ct_home.mkdir(parents=True)
        self.log = root / "calls.log"

    def tearDown(self):
        self.tmp.cleanup()

    def create(self, image_text="image", digest_of="image", **extra):
        digest = hashlib.sha256(digest_of.encode()).hexdigest()
        script = (
            'source "$CLI"; LIMACTL="$STUBBIN/limactl"; REPO="$REPO_DIR"; '
            'UBUNTU_DIGEST_ARM64="sha256:%s"; UBUNTU_DIGEST_AMD64="sha256:%s"; '
            'render_yaml "$CT_HOME/lima.yaml" 2 4 20 7717 || exit 9; '
            'create_vm 2 4 20 7717; echo "rc=$?"' % (digest, digest))
        env = {"HOME": str(self.ct_home.parent), "PATH": "%s:/usr/bin:/bin:/usr/sbin:/sbin" % self.bin,
               "CYBERTRON_HOME": str(self.ct_home), "STUB_LOG": str(self.log), "CLI": str(CLI),
               "CYBERTRON_SECURITY": "/usr/bin/false",
               "STUBBIN": str(self.bin), "REPO_DIR": str(REPO), "STUB_IMAGE_TEXT": image_text,
               "CYBERTRON_NO_OPEN": "1"}
        env.update(extra)
        res = subprocess.run([SYSTEM_BASH, "-c", script], env=env, capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, timeout=60)
        calls = self.log.read_text() if self.log.exists() else ""
        return res, calls

    def test_lima_works_so_curl_is_never_used(self):
        res, calls = self.create()
        self.assertIn("rc=0", res.stdout, res.stderr)
        self.assertNotIn("curl ", calls)

    def test_a_failed_download_falls_back_to_curl(self):
        res, calls = self.create(STUB_FAIL_START="failed to download https://cloud-images...: TLS handshake timeout")
        self.assertIn("rc=0", res.stdout, res.stderr)
        self.assertIn("downloading it with curl", res.stdout)
        self.assertIn("curl ", calls)
        self.assertIn("--proto =https", calls)
        self.assertIn("delete --force cybertron", calls)
        starts = [l for l in calls.splitlines() if l.startswith("location:")]
        self.assertEqual(len(starts), 2, calls)
        self.assertIn("https://cloud-images", starts[0])
        self.assertIn(str(self.ct_home / "cache"), starts[1])
        # The copy is gone afterwards and the definition points at the download URLs again.
        self.assertFalse((self.ct_home / "cache").exists())
        self.assertIn('location: "https://cloud-images', (self.ct_home / "lima.yaml").read_text())
        self.assertNotIn("limactl start failed", res.stderr)

    def test_a_wrong_checksum_is_refused_and_removed(self):
        res, calls = self.create(image_text="tampered", STUB_FAIL_START="failed to download x")
        self.assertIn("rc=1", res.stdout)
        self.assertIn("does not match its pinned checksum", res.stderr)
        self.assertEqual(list((self.ct_home / "cache").glob("*.img")), [])
        self.assertEqual(sum(1 for l in calls.splitlines() if l.startswith("location:")), 1)

    def test_curl_failing_too_is_reported(self):
        res, calls = self.create(STUB_FAIL_START="failed to download x", STUB_CURL_FAIL="1")
        self.assertIn("rc=1", res.stdout)
        self.assertIn("with curl failed too", res.stderr)

    def test_other_start_failures_do_not_download(self):
        res, calls = self.create(STUB_FAIL_START="vz: something else broke")
        self.assertIn("rc=1", res.stdout)
        self.assertNotIn("curl ", calls)
        self.assertIn("limactl start failed", res.stderr)


@unittest.skipUnless(BASH, "bash not available")
class TestUnfinishedVm(unittest.TestCase):
    """A first start whose image download failed leaves lima.yaml without a disk."""

    def check(self, *files):
        with tempfile.TemporaryDirectory() as tmp:
            inst = Path(tmp) / ".ct" / "lima" / "cybertron"
            inst.mkdir(parents=True)
            for name in files:
                (inst / name).write_text("x")
            env = {"HOME": tmp, "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "CYBERTRON_HOME": str(Path(tmp) / ".ct"),
                   "CYBERTRON_SECURITY": "/usr/bin/false",
                   "CLI": str(CLI)}
            res = subprocess.run([SYSTEM_BASH, "-c", 'source "$CLI"; vm_unfinished && echo yes || echo no'],
                                 env=env, capture_output=True, text=True, timeout=30)
            return res.stdout.strip()

    def test_no_disk_is_unfinished(self):
        self.assertEqual(self.check("lima.yaml", "cloud-config.yaml", "vz-identifier"), "yes")

    def test_a_disk_means_a_real_vm(self):
        for disk in ("disk", "diffdisk", "basedisk"):
            self.assertEqual(self.check("lima.yaml", disk), "no", disk)

    def test_no_instance_is_not_unfinished(self):
        self.assertEqual(self.check(), "no")

    def test_install_removes_it_only_when_stopped(self):
        body = function_body(cli_text(), "cmd_install")
        self.assertIn('[ "$state" = Stopped ] && vm_unfinished', body)


@unittest.skipUnless(BASH, "bash not available")
class TestRefusesRoot(unittest.TestCase):
    def run_as_root(self, *args, **extra):
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "id"
            stub.write_text('#!/bin/bash\n[ "$1" = "-u" ] && { echo 0; exit 0; }\nexec /usr/bin/id "$@"\n')
            stub.chmod(0o755)
            env = {"HOME": tmp, "PATH": "%s:/usr/bin:/bin:/usr/sbin:/sbin" % tmp,
                   "CYBERTRON_HOME": str(Path(tmp) / ".ct"), "CYBERTRON_NO_OPEN": "1",
                   "CYBERTRON_SECURITY": "/usr/bin/false"}
            env.update(extra)
            return subprocess.run([SYSTEM_BASH, str(CLI)] + list(args), env=env, capture_output=True, text=True,
                                  stdin=subprocess.DEVNULL, timeout=60)

    def test_install_under_sudo_is_refused(self):
        res = self.run_as_root("install")
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertIn("do not run this with sudo", res.stderr)

    def test_help_still_works(self):
        self.assertEqual(self.run_as_root("help").returncode, 0)


if __name__ == "__main__":
    unittest.main()
