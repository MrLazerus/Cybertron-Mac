"""Static and dry checks for the VM/Windows host files that can run without a VM:
shell syntax (bash -n), systemd unit contents, the XFCE defaults writer (run against a temp
HOME), provisioning package lists, PowerShell 5.1 compatibility heuristics and assets.
"""
from __future__ import annotations

import configparser
import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
VM = REPO / "vm"
WINDOWS = REPO / "windows"
BASH = shutil.which("bash")

SHELL_SCRIPTS = sorted(list((VM / "session").glob("*.sh")) + [VM / "provision.sh", VM / "source-files.sh", REPO / "scripts/dev-parallels.sh"])
UNITS = ["cybertron.service", "cybertron-firewall.service", "cybertron-desktop@.service", "cybertron-programd@.service"]

# Options that imply NoNewPrivileges=yes for a service with User= set. They would silently
# break `sudo` for programs (allow_sudo) and for the control server (sudo gridctl).
NNP_OPTIONS = {
    "NoNewPrivileges", "ProtectKernelTunables", "ProtectKernelModules", "ProtectKernelLogs",
    "ProtectClock", "ProtectHostname", "PrivateDevices", "RestrictNamespaces", "RestrictRealtime",
    "RestrictSUIDSGID", "LockPersonality", "MemoryDenyWriteExecute", "SystemCallFilter",
    "SystemCallArchitectures", "RestrictAddressFamilies", "SystemCallLog",
}


def read_unit(name):
    """Parse a unit file into {section: [(key, value), ...]} keeping duplicate keys."""
    sections = {}
    current = None
    for raw in (VM / "systemd" / name).read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = sections.setdefault(line[1:-1], [])
            continue
        assert current is not None and "=" in line, "bad line in %s: %r" % (name, raw)
        key, value = line.split("=", 1)
        current.append((key.strip(), value.strip()))
    return sections


def values(unit, section, key):
    return [v for k, v in unit.get(section, []) if k == key]


@unittest.skipUnless(BASH, "bash not available")
class TestShellSyntax(unittest.TestCase):
    def test_all_scripts_exist_and_parse(self):
        self.assertGreaterEqual(len(SHELL_SCRIPTS), 8)
        for script in SHELL_SCRIPTS:
            proc = subprocess.run([BASH, "-n", str(script)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  universal_newlines=True)
            self.assertEqual(proc.returncode, 0, "%s: %s" % (script, proc.stderr))

    def test_scripts_are_executable_with_shebang_and_lf(self):
        for script in SHELL_SCRIPTS + [VM / "gridctl"]:
            data = script.read_bytes()
            self.assertTrue(data.startswith(b"#!"), script)
            self.assertNotIn(b"\r\n", data, "%s has CRLF line endings" % script)
            self.assertTrue(script.stat().st_mode & stat.S_IXUSR, "%s is not executable" % script)

    def test_gridctl_compiles(self):
        source = (VM / "gridctl").read_text()
        compile(source, str(VM / "gridctl"), "exec")
        self.assertTrue(source.startswith("#!/usr/bin/python3"))

    def test_session_scripts_reject_bad_slugs(self):
        for name in ("desktop-session.sh", "programd-run.sh"):
            for slug in ("", "Bad", "a b", "../x", "9a", "a;b"):
                proc = subprocess.run([BASH, str(VM / "session" / name), slug], stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, universal_newlines=True,
                                      env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")})
                self.assertEqual(proc.returncode, 64, "%s accepted slug %r" % (name, slug))

    def test_dev_parallels_argument_validation(self):
        script = str(REPO / "scripts/dev-parallels.sh")
        for args in ([], ["a;b"], ["-oProxyCommand=x"], ["user@host", "-p", "x"], ["a", "b"], ["user@host", "--wat"]):
            proc = subprocess.run([BASH, script] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  universal_newlines=True)
            self.assertEqual(proc.returncode, 2, "args %r: %s" % (args, proc.stderr))
        proc = subprocess.run([BASH, script, "--help"], stdout=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("ssh-target", proc.stdout)


class TestDesktopSession(unittest.TestCase):
    def setUp(self):
        self.text = (VM / "session/desktop-session.sh").read_text()

    def test_single_xtigervnc_invocation_with_contract_flags(self):
        code = "\n".join(line for line in self.text.splitlines() if not line.lstrip().startswith("#"))
        self.assertEqual(len(re.findall(r"^\s*Xtigervnc\b", code, re.M)), 1)
        start = code.index("Xtigervnc \":${DISPLAY_NUM}\"")
        invocation = code[start:code.index("x_pid=$!", start)]
        for flag in ("-geometry \"$GEOMETRY\"", "-depth 24", "-SecurityTypes None",
                     "-rfbunixpath \"$vnc_sock\"", "-rfbunixmode 0660", "-auth \"$XAUTHORITY\"",
                     "-nolisten tcp", "$XVNC_TCP_FLAGS"):
            self.assertIn(flag, invocation)
        self.assertIn('XVNC_TCP_FLAGS="-rfbport -1 -localhost"', code)

    def test_cleans_stale_state_and_fails_when_x_dies(self):
        self.assertIn('rm -f "/tmp/.X${DISPLAY_NUM}-lock" "/tmp/.X11-unix/X${DISPLAY_NUM}" "$vnc_sock"', self.text)
        self.assertIn("dbus-run-session -- \"$0\" --inner \"$slug\"", self.text)
        self.assertIn("exec startxfce4", self.text)
        self.assertIn('wait -n "$x_pid" "$session_pid"', self.text)
        self.assertTrue(self.text.rstrip().endswith("exit 1"))
        self.assertIn("xauth -q -f \"$XAUTHORITY\" add", self.text)

    def test_no_logind_session_and_private_runtime_dir(self):
        code = "\n".join(line for line in self.text.splitlines() if not line.lstrip().startswith("#"))
        self.assertNotIn("/run/user/", code)
        self.assertIn('xdg_dir="${run_dir}/xdg"', code)
        self.assertIn('export XDG_RUNTIME_DIR="$xdg_dir"', code)
        self.assertIn("chmod u=rwx,go=,g-s", code)

    def test_x_starts_before_anything_slow(self):
        # session-prep (root) frees the display's abstract socket name right before this script
        # runs; the X server must claim it before the (slow) desktop defaults are written
        code = "\n".join(line for line in self.text.splitlines() if not line.lstrip().startswith("#"))
        self.assertLess(code.index('Xtigervnc ":${DISPLAY_NUM}"'), code.index("program-defaults.sh"))
        self.assertLess(code.index("trap on_term"), code.index("program-defaults.sh"))
        # the abstract listener stays on: clients try it first, so dropping it would let
        # another program impersonate this display
        self.assertNotIn("-nolisten local", code)

    def test_browser_wrapper_never_drops_the_sandbox_on_its_own(self):
        text = (VM / "session/browser.sh").read_text()
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        self.assertEqual(code.count("--no-sandbox"), 1)
        self.assertLess(code.index("if [ -e /etc/cybertron/allow-no-sandbox ]; then"), code.index("--no-sandbox"))
        self.assertIn("xmessage", code)

    def test_program_terminal_follows_the_log(self):
        text = (VM / "session/program-terminal.sh").read_text()
        self.assertIn('--title="PROGRAM TERMINAL"', text)
        self.assertIn('tail -n 200 -F "$log"', text)
        self.assertIn(".cybertron/terminal.log", text)

    def test_browser_wrapper_uses_spec_flags(self):
        text = (VM / "session/browser.sh").read_text()
        for flag in ("--remote-debugging-port=", "--remote-debugging-address=127.0.0.1", "--user-data-dir=",
                     "--no-first-run", "--no-default-browser-check", "/etc/cybertron/browser",
                     ".cybertron/chrome-profile"):
            self.assertIn(flag, text)


class TestSystemdUnits(unittest.TestCase):
    def test_units_exist_and_have_install_sections(self):
        for name in UNITS:
            unit = read_unit(name)
            self.assertIn("Unit", unit)
            self.assertIn("Service", unit)
            self.assertEqual(values(unit, "Install", "WantedBy"), ["multi-user.target"], name)
            self.assertEqual(len(values(unit, "Service", "ExecStart")), 1, name)

    def test_nothing_implies_no_new_privileges(self):
        for name in UNITS:
            keys = {k for k, _ in read_unit(name)["Service"]}
            self.assertEqual(keys & NNP_OPTIONS, set(), "%s would break sudo" % name)

    def test_server_unit(self):
        unit = read_unit("cybertron.service")
        self.assertEqual(values(unit, "Service", "User"), ["cybertron"])
        self.assertEqual(values(unit, "Service", "Group"), ["cybertron"])
        self.assertEqual(values(unit, "Service", "EnvironmentFile"), ["/etc/cybertron/cybertron.env"])
        self.assertEqual(values(unit, "Service", "ExecStart"), ["/usr/bin/python3 -m cybertron"])
        self.assertIn("PYTHONPATH=/opt/cybertron/common:/opt/cybertron/server:/opt/cybertron/programd",
                      values(unit, "Service", "Environment"))
        # gridctl creates users/homes from inside this unit's namespace
        keys = {k for k, _ in unit["Service"]}
        self.assertEqual(keys & {"ProtectSystem", "ProtectHome", "PrivateTmp", "ReadOnlyPaths"}, set())

    def test_desktop_unit(self):
        unit = read_unit("cybertron-desktop@.service")
        svc = "Service"
        self.assertEqual(values(unit, svc, "User"), ["program-%i"])
        # no PAM session: it would move the desktop into a logind scope and start a
        # `systemd --user` manager, both outside this unit's cgroup and sandbox
        self.assertEqual(values(unit, svc, "PAMName"), [])
        self.assertEqual(values(unit, svc, "KillMode"), ["control-group"])
        # one private /tmp per program (X lock + socket out of reach of other programs)
        # and its own small /dev where that works ("-": without it the unit still starts), see test_no_gpu_passthrough.py
        self.assertEqual(values(unit, svc, "BindPaths"), [
            "/var/lib/cybertron-tmp/%i:/tmp", "-/var/lib/cybertron-dev/%i:/dev", "-/dev/pts:/dev/pts", "-/dev/shm:/dev/shm"])
        hidden = " ".join(values(unit, svc, "InaccessiblePaths")).split()
        for path in ("-/var/lib/cybertron", "-/etc/cybertron/setup-token", "-/mnt/wslg", "-/run/WSL",
                     "-/usr/lib/wsl", "-/dev/dxg", "-/dev/dri", "-/dev/kfd", "-/dev/nvidiactl"):
            self.assertIn(path, hidden)
        # fail closed without Requires= (which would stop desktops on a firewall restart)
        self.assertIn("cybertron-firewall.service", " ".join(values(unit, "Unit", "After")))
        self.assertEqual(values(unit, "Unit", "Requires"), [])
        self.assertEqual(values(unit, "Unit", "BindsTo"), [])
        self.assertEqual(values(unit, svc, "EnvironmentFile"), ["/etc/cybertron/programs/%i.conf"])
        self.assertEqual(values(unit, svc, "ExecStart"), ["/opt/cybertron/vm/session/desktop-session.sh %i"])
        self.assertEqual(values(unit, svc, "ExecStartPre"), ["+/opt/cybertron/vm/gridctl session-prep %i"])
        self.assertEqual(values(unit, svc, "Restart"), ["on-failure"])
        self.assertEqual(values(unit, svc, "Group"), [])  # primary group must stay program-<slug>
        self.assertEqual({k for k, _ in unit[svc]} & {"PrivateTmp", "ProtectSystem", "ProtectHome"}, set())
        self.assertIn("cybertron-programd@%i.service", " ".join(values(unit, "Unit", "Wants")))

    def test_programd_unit(self):
        unit = read_unit("cybertron-programd@.service")
        svc = "Service"
        self.assertEqual(values(unit, svc, "User"), ["program-%i"])
        self.assertEqual(values(unit, "Unit", "After"), ["cybertron-desktop@%i.service"])
        self.assertEqual(values(unit, "Unit", "BindsTo"), ["cybertron-desktop@%i.service"])
        self.assertEqual(values(unit, svc, "EnvironmentFile"),
                         ["/etc/cybertron/programs/%i.conf"])   # the .env is read by programd, verbatim
        self.assertEqual(values(unit, svc, "ExecStart"), ["/opt/cybertron/vm/session/programd-run.sh %i"])
        # same private /tmp and the same hidden paths as the desktop unit
        desktop = read_unit("cybertron-desktop@.service")
        self.assertEqual(values(unit, svc, "BindPaths"), values(desktop, svc, "BindPaths"))
        self.assertEqual(sorted(" ".join(values(unit, svc, "InaccessiblePaths")).split()),
                         sorted(" ".join(values(desktop, svc, "InaccessiblePaths")).split()))
        self.assertEqual(values(unit, svc, "PAMName"), [])
        wrapper = (VM / "session/programd-run.sh").read_text()
        # readiness = session.env (written by the program's own desktop session), not a path in /tmp
        code = "\n".join(line for line in wrapper.splitlines() if not line.lstrip().startswith("#"))
        self.assertIn('while [ ! -s "$session_env" ]; do', code)
        self.assertNotIn("/tmp/.X11-unix", code)
        self.assertIn('export DISPLAY=":${DISPLAY_NUM}"', wrapper)
        self.assertIn('exec /usr/bin/python3 -m cybertron_programd --slug "$slug"', wrapper)
        self.assertIn("PYTHONPATH=/opt/cybertron/common:/opt/cybertron/server:/opt/cybertron/programd", wrapper)

    def test_firewall_unit(self):
        unit = read_unit("cybertron-firewall.service")
        self.assertEqual(values(unit, "Service", "Type"), ["oneshot"])
        self.assertEqual(values(unit, "Service", "ExecStart"), ["/opt/cybertron/vm/gridctl firewall-sync"])
        self.assertEqual(values(unit, "Service", "RemainAfterExit"), ["yes"])
        # a restart/reload of nftables.service (which flushes the ruleset) re-applies ours
        self.assertEqual(values(unit, "Unit", "PartOf"), ["nftables.service"])
        self.assertEqual(values(unit, "Unit", "ReloadPropagatedFrom"), ["nftables.service"])
        self.assertIn("nftables.service", " ".join(values(unit, "Unit", "After")))

    def test_firewall_watchdog_timer(self):
        service = read_unit("cybertron-firewall-check.service")
        self.assertEqual(values(service, "Service", "Type"), ["oneshot"])
        self.assertEqual(values(service, "Service", "ExecStart"), ["/opt/cybertron/vm/gridctl firewall-check"])
        self.assertNotIn("Install", service)  # started by the timer only
        timer = read_unit("cybertron-firewall-check.timer")
        self.assertEqual(values(timer, "Install", "WantedBy"), ["timers.target"])
        self.assertTrue(values(timer, "Timer", "OnUnitActiveSec"))
        self.assertTrue(values(timer, "Timer", "OnBootSec"))
        provision = (VM / "provision.sh").read_text()
        self.assertIn("systemctl enable --now cybertron-firewall-check.timer", provision)
        for name in ("cybertron-firewall-check.service", "cybertron-firewall-check.timer"):
            self.assertRegex(provision, r"for unit in [^;]*%s" % re.escape(name))

    def test_exec_paths_point_at_files_in_the_repo(self):
        for name in UNITS + ["cybertron-firewall-check.service"]:
            for key in ("ExecStart", "ExecStartPre", "ExecReload"):
                for value in values(read_unit(name), "Service", key):
                    path = value.lstrip("+-").split()[0]
                    if path.startswith("/opt/cybertron/"):
                        self.assertTrue((REPO / path[len("/opt/cybertron/"):]).is_file(), path)


@unittest.skipUnless(BASH, "bash not available")
class TestProgramDefaults(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.themes = self.home / "_themes"
        self.env = {
            "HOME": str(self.home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "CYBERTRON_THEME_DIR": str(self.themes), "CYBERTRON_ICON_DIR": str(self.home / "_icons"),
            "CYBERTRON_ALLOW_ROOT": "1",
        }

    def tearDown(self):
        self._tmp.cleanup()

    def run_defaults(self, *args):
        proc = subprocess.run([BASH, str(VM / "session/program-defaults.sh"), *args], env=self.env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def channel(self, name):
        path = self.home / ".config/xfce4/xfconf/xfce-perchannel-xml" / (name + ".xml")
        root = ET.parse(str(path)).getroot()
        self.assertEqual(root.tag, "channel")
        self.assertEqual(root.get("name"), name)
        return root

    def prop(self, root, path):
        node = root
        for part in path.strip("/").split("/"):
            node = next((c for c in node.findall("property") if c.get("name") == part), None)
            self.assertIsNotNone(node, "missing property %s" % path)
        return node.get("value")

    def test_writes_wellformed_xfce_channels(self):
        self.run_defaults()
        desktop = self.channel("xfce4-desktop")
        image = self.prop(desktop, "/backdrop/screen0/monitorVNC-0/workspace0/last-image")
        self.assertTrue(image.startswith("/opt/cybertron/vm/assets/wallpaper."))
        self.assertEqual(self.prop(self.channel("xfwm4"), "/general/use_compositing"), "false")
        session = self.channel("xfce4-session")
        self.assertEqual(self.prop(session, "/general/SaveOnExit"), "false")
        self.assertEqual(self.prop(session, "/general/PromptOnLogout"), "false")
        self.assertEqual(self.prop(session, "/shutdown/LockScreen"), "false")
        self.assertEqual(self.prop(self.channel("xfce4-screensaver"), "/saver/enabled"), "false")
        self.assertEqual(self.prop(self.channel("xfce4-power-manager"), "/xfce4-power-manager/dpms-enabled"), "false")
        self.channel("xfce4-terminal")

    def test_single_panel_with_menu_tasklist_clock(self):
        self.run_defaults()
        panel = self.channel("xfce4-panel")
        panels = next(c for c in panel.findall("property") if c.get("name") == "panels")
        self.assertEqual([v.get("value") for v in panels.findall("value")], ["1"])
        plugins = next(c for c in panel.findall("property") if c.get("name") == "plugins")
        kinds = [c.get("value") for c in plugins.findall("property")]
        self.assertEqual(kinds, ["applicationsmenu", "tasklist", "separator", "clock"])
        ids = next(c for c in panels.find("property[@name='panel-1']").findall("property")
                   if c.get("name") == "plugin-ids")
        self.assertEqual([v.get("value") for v in ids.findall("value")], ["1", "2", "3", "4"])

    def test_theme_follows_what_is_installed(self):
        self.run_defaults()
        self.assertEqual(self.prop(self.channel("xsettings"), "/Net/ThemeName"), "Adwaita-dark")
        (self.themes / "Greybird-dark/xfwm4").mkdir(parents=True)
        self.run_defaults("--force")
        self.assertEqual(self.prop(self.channel("xsettings"), "/Net/ThemeName"), "Greybird-dark")
        self.assertEqual(self.prop(self.channel("xfwm4"), "/general/theme"), "Greybird-dark")

    def test_launchers_and_autostart(self):
        self.run_defaults()
        desktop = self.home / "Desktop"
        for name in ("cybertron-browser.desktop", "cybertron-terminal.desktop"):
            path = desktop / name
            self.assertTrue(path.is_file(), name)
            self.assertTrue(path.stat().st_mode & stat.S_IXUSR, "%s must be executable" % name)
            parser = configparser.ConfigParser(interpolation=None)
            parser.optionxform = str
            parser.read(str(path))
            self.assertEqual(parser["Desktop Entry"]["Type"], "Application")
            self.assertTrue(parser["Desktop Entry"]["Exec"])
        browser = (desktop / "cybertron-browser.desktop").read_text()
        self.assertIn("Exec=/opt/cybertron/vm/session/browser.sh %U", browser)
        autostart = self.home / ".config/autostart"
        terminal = (autostart / "cybertron-terminal.desktop").read_text()
        self.assertIn("Name=PROGRAM TERMINAL", terminal)
        self.assertIn("Exec=/opt/cybertron/vm/session/program-terminal.sh --window", terminal)
        for blocked in ("xfce4-screensaver", "light-locker", "xfce4-power-manager", "xscreensaver"):
            self.assertIn("Hidden=true", (autostart / (blocked + ".desktop")).read_text())
        self.assertTrue((self.home / ".cybertron/inbox").is_dir())
        self.assertTrue((self.home / ".cybertron/terminal.log").is_file())

    def test_idempotent_and_respects_user_changes_until_forced(self):
        self.run_defaults()
        xfwm = self.home / ".config/xfce4/xfconf/xfce-perchannel-xml/xfwm4.xml"
        xfwm.write_text("<channel name=\"xfwm4\" version=\"1.0\"/>\n")
        self.run_defaults()
        self.assertEqual(xfwm.read_text(), "<channel name=\"xfwm4\" version=\"1.0\"/>\n")
        self.run_defaults("--force")
        self.assertIn("use_compositing", xfwm.read_text())

    def test_refuses_root_marker(self):
        text = (VM / "session/program-defaults.sh").read_text()
        self.assertIn("refusing to run as root", text)


class TestProvision(unittest.TestCase):
    def setUp(self):
        self.text = (VM / "provision.sh").read_text()

    def package_list(self, name):
        match = re.search(r"^%s=\(\n(.*?)^\)" % name, self.text, re.S | re.M)
        self.assertIsNotNone(match, name)
        return match.group(1).split()

    def test_required_packages_present(self):
        packages = set(self.package_list("PKGS_BASE") + self.package_list("PKGS_DESKTOP"))
        required = {
            "python3-aiohttp", "xfce4-session", "xfwm4", "xfdesktop4", "xfce4-panel", "xfce4-terminal",
            "thunar", "xfce4-settings", "dbus-x11", "tigervnc-standalone-server", "novnc", "xdotool",
            "wmctrl", "imagemagick", "fonts-dejavu", "fonts-liberation", "fonts-noto-color-emoji",
            "nftables", "sudo", "curl", "git", "jq", "unzip", "python3-venv", "python3-pip", "xauth",
        }
        self.assertEqual(required - packages, set())
        self.assertTrue({"scrot", "maim"} & packages, "a screenshot tool is required")

    def test_nothing_that_blanks_or_locks_is_installed(self):
        packages = set(self.package_list("PKGS_BASE") + self.package_list("PKGS_DESKTOP"))
        forbidden = {"xfce4-screensaver", "light-locker", "xscreensaver", "xfce4-power-manager", "xfce4",
                     "xfce4-goodies", "xubuntu-desktop", "chromium-browser", "snapd"}
        self.assertEqual(packages & forbidden, set())
        self.assertIn("--no-install-recommends", self.text)

    def test_noninteractive_and_safe_shell_options(self):
        self.assertIn("set -Eeuo pipefail", self.text)
        self.assertIn("export DEBIAN_FRONTEND=noninteractive", self.text)
        self.assertNotIn("read -p", self.text)

    def test_browser_sources(self):
        self.assertIn("deb [arch=amd64] https://dl.google.com/linux/chrome/deb/ stable main", self.text)
        self.assertIn("ppa:xtradeb/apps", self.text)
        self.assertIn("Pin: release o=LP-PPA-xtradeb-apps", self.text)
        self.assertIn('> "$ETC_DIR/browser"', self.text)

    def test_sudoers_validated_and_units_enabled(self):
        self.assertIn("cybertron ALL=(root) NOPASSWD: /opt/cybertron/vm/gridctl", self.text)
        self.assertIn('visudo -cf "$sudoers_tmp"', self.text)
        self.assertIn("d /run/cybertron 0755 root root -", self.text)
        self.assertIn("d /run/cybertron-hostgpu 0750 root cybertron -", self.text)      # programs cannot look into it
        self.assertIn("systemctl enable cybertron-firewall.service cybertron.service", self.text)
        self.assertIn('chown root:cybertron "$ETC_DIR/setup-token"; chmod 0640 "$ETC_DIR/setup-token"', self.text)
        for unit in UNITS:
            self.assertIn(unit, self.text)

    def test_tool_daemons_are_restarted_on_every_update(self):
        code = "\n".join(line for line in self.text.splitlines() if not line.lstrip().startswith("#"))
        restart_programd = code.index("systemctl try-restart 'cybertron-programd@*.service'")
        restart_server = code.index("systemctl restart cybertron.service")
        reload_units = code.index("systemctl daemon-reload", code.index("cybertron-firewall-check.timer 'cybertron-desktop@.service'"))
        self.assertLess(reload_units, restart_programd)   # the new unit file is used
        self.assertLess(restart_programd, restart_server)  # the new server finds new daemons
        block = code[code.rindex('if [ "$OPT_NO_START" -eq 0 ]; then', 0, restart_programd):restart_programd]
        self.assertIn('if [ "$OPT_RESTART_PROGRAMS" -eq 0 ]; then', block)
        self.assertIn("|| warn", code[restart_programd:restart_server])  # one broken program never fails the install

    def test_chromium_gets_an_apparmor_userns_profile(self):
        text = self.text
        self.assertIn("/etc/apparmor.d/cybertron-chromium", text)
        match = re.search(r"<<PROFILE\n(.*?)\nPROFILE\n", text, re.S)
        self.assertIsNotNone(match)
        body = "\n".join(line for line in match.group(1).splitlines() if line.strip() and not line.startswith("#"))
        self.assertEqual(body.split("\n")[0], "abi <abi/4.0>,")
        self.assertIn("include <tunables/global>", body)
        self.assertIn("profile cybertron-chromium ${elf} flags=(unconfined) {", body)
        self.assertRegex(body, r"\{\n\s+userns,\n")
        self.assertIn("include if exists <local/cybertron-chromium>", body)
        # attached to the real ELF, not to the /usr/bin/chromium shell wrapper
        self.assertIn("for candidate in /usr/lib/chromium/chromium ", text)
        self.assertIn('apparmor_parser -r "$profile"', text)
        # skipped where AppArmor / the restriction does not exist (WSL kernels)
        self.assertIn("[ -d /sys/kernel/security/apparmor ] || return 0", text)
        self.assertIn("[ -e /proc/sys/kernel/apparmor_restrict_unprivileged_userns ] || return 0", text)
        # called unconditionally (not only when the browser gets installed)
        self.assertRegex(text, r"(?m)^install_chromium_apparmor$")
        # never "fixed" by switching the restriction off for the whole VM
        self.assertNotRegex(text, r"apparmor_restrict_unprivileged_userns\s*=\s*0")
        self.assertNotIn("sysctl -w", text)

    def test_no_sandbox_is_an_explicit_operator_choice(self):
        self.assertIn("--allow-no-sandbox) OPT_ALLOW_NO_SANDBOX=1; shift ;;", self.text)
        self.assertIn(': > "$ETC_DIR/allow-no-sandbox"', self.text)
        created = self.text.index(': > "$ETC_DIR/allow-no-sandbox"')
        guard = self.text.rindex("if [", 0, created)
        self.assertIn('"$OPT_ALLOW_NO_SANDBOX" -eq 1', self.text[guard:created])

    def test_program_accounts_are_locked_down(self):
        text = self.text
        self.assertIn("/etc/polkit-1/rules.d/49-cybertron.rules", text)
        self.assertIn('subject.isInGroup("cybertron-programs")', text)
        self.assertIn("return polkit.Result.NO;", text)
        self.assertIn("D /var/lib/cybertron-tmp 0700 root root -", text)
        self.assertIn("D /var/lib/cybertron-dev 0711 root root -", text)
        self.assertIn("ExecStartPost=+-/opt/cybertron/vm/gridctl resolver-sync", text)
        self.assertIn("/etc/systemd/system/systemd-resolved.service.d/cybertron.conf", text)

    def test_env_file_documents_allowed_hosts(self):
        self.assertEqual(self.text.count("#CYBERTRON_ALLOWED_HOSTS="), 2)  # new file and upgrade path
        self.assertNotRegex(self.text, r"(?m)^CYBERTRON_ALLOWED_HOSTS=")

    def test_wsl_lockdown_is_written_and_reported(self):
        text = self.text
        for call in ("wsl_conf_set /etc/wsl.conf boot systemd true",
                     "wsl_conf_set /etc/wsl.conf interop enabled false",
                     "wsl_conf_set /etc/wsl.conf interop appendWindowsPath false",
                     "wsl_conf_set /etc/wsl.conf automount enabled false",
                     "wsl_conf_set /etc/wsl.conf automount ldconfig false",
                     "wsl_conf_set /etc/wsl.conf gpu enabled false"):
            self.assertIn(call, text)
        # written in the same pass that enables systemd (one distro restart applies everything)
        self.assertLess(text.index("wsl_conf_set /etc/wsl.conf automount enabled false"),
                        text.index("if [ ! -d /run/systemd/system ]; then"))
        self.assertIn("--wsl-keep-windows-drives) OPT_WSL_KEEP=1; shift ;;", text)
        self.assertIn("RESTART REQUIRED", text)
        self.assertIn("wsl --terminate", text)
        self.assertIn("wsl --shutdown", text)
        self.assertIn("ln -sfn /dev/null /etc/binfmt.d/WSLInterop.conf", text)
        self.assertIn("--uninstall) OPT_UNINSTALL=1; shift ;;", text)

    @unittest.skipUnless(BASH and shutil.which("awk"), "bash/awk not available")
    def test_wsl_conf_set_is_section_scoped_and_idempotent(self):
        match = re.search(r"# >>> wsl_conf_set\n(.*?)# <<< wsl_conf_set\n", self.text, re.S)
        self.assertIsNotNone(match)
        function = match.group(1)

        def apply(content, *settings):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "wsl.conf"
                if content is not None:
                    path.write_bytes(content.encode())
                script = function + "\n" + "\n".join(
                    'wsl_conf_set "$1" %s %s %s || exit 9' % triple for triple in settings)
                for _ in range(2):  # the second pass must change nothing
                    proc = subprocess.run([BASH, "-c", script, "x", str(path)], stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE, universal_newlines=True)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    first = path.read_text() if _ == 0 else first
                self.assertEqual(path.read_text(), first, "not idempotent")
                return first

        def parse(text):
            parser = configparser.ConfigParser(interpolation=None, strict=True)  # strict: no duplicate sections/keys
            parser.optionxform = str
            parser.read_string(text)
            return {name: dict(parser[name]) for name in parser.sections()}

        lockdown = (("boot", "systemd", "true"), ("interop", "enabled", "false"),
                    ("interop", "appendWindowsPath", "false"), ("automount", "enabled", "false"))
        want = {"boot": {"systemd": "true"}, "interop": {"enabled": "false", "appendWindowsPath": "false"},
                "automount": {"enabled": "false"}}
        self.assertEqual(parse(apply(None, *lockdown)), want)
        self.assertEqual(parse(apply("", *lockdown)), want)
        # existing values are replaced inside their own section only; other keys and comments stay
        existing = ("# my settings\n[automount]\nenabled = true\noptions = \"metadata\"\n\n"
                    "[interop]\n enabled=true\nappendWindowsPath = true\n\n[boot]\nsystemd=false\ncommand=\"x\"\n"
                    "[user]\ndefault=me\n")
        result = apply(existing, *lockdown)
        self.assertEqual(parse(result), {
            "automount": {"enabled": "false", "options": '"metadata"'},
            "interop": {"enabled": "false", "appendWindowsPath": "false"},
            "boot": {"systemd": "true", "command": '"x"'},
            "user": {"default": "me"},
        })
        self.assertIn("# my settings", result)
        # "enabled" of one section never leaks into the other
        only_interop = parse(apply("[automount]\nenabled=true\n", ("interop", "enabled", "false")))
        self.assertEqual(only_interop, {"automount": {"enabled": "true"}, "interop": {"enabled": "false"}})
        # section names and keys are matched case-insensitively, CRLF files are handled
        crlf = parse(apply("[Interop]\r\nEnabled=true\r\n", ("interop", "enabled", "false")))
        self.assertEqual(crlf, {"Interop": {"enabled": "false"}})
        # a key that is repeated (also in a repeated section) ends up exactly once
        twice = apply("[interop]\nenabled=true\nenabled=true\n[boot]\nsystemd=true\n[interop]\nenabled=true\n",
                      ("interop", "enabled", "false"))
        self.assertEqual(twice.count("enabled="), 1)
        self.assertIn("enabled=false", twice)
        # a commented-out key is not mistaken for the key
        commented = apply("[interop]\n#enabled=true\n", ("interop", "enabled", "false"))
        self.assertIn("#enabled=true", commented)
        self.assertIn("\nenabled=false", commented)

    @unittest.skipUnless(BASH, "bash not available")
    def test_option_parsing_fails_before_touching_the_system(self):
        script = str(VM / "provision.sh")
        for args in (["--port", "0"], ["--port", "x"], ["--bind", "not an ip"], ["--browser", "netscape"], ["--wat"]):
            proc = subprocess.run([BASH, script] + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  universal_newlines=True)
            self.assertEqual(proc.returncode, 1, args)
            self.assertIn("ERROR", proc.stderr)
        proc = subprocess.run([BASH, script, "--help"], stdout=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("--skip-packages", proc.stdout)
        for option in ("--allow-no-sandbox", "--wsl-keep-windows-drives", "--wsl-keep-gpu", "--uninstall", "--restart-programs"):
            self.assertIn(option, proc.stdout)
        self.assertNotIn("set -Eeuo", proc.stdout)


class TestWindowsScripts(unittest.TestCase):
    SCRIPTS = ["Install-Cybertron.ps1", "Start-Cybertron.ps1"]

    def read(self, name):
        return (WINDOWS / name).read_text(encoding="ascii")  # 5.1 reads BOM-less files as ANSI

    def code_only(self, text):
        """Drop comments, here-strings and string literals (roughly) for syntax heuristics."""
        text = re.sub(r"<#.*?#>", "", text, flags=re.S)
        text = re.sub(r"@'\n.*?\n'@", "''", text, flags=re.S)
        text = re.sub(r"'[^'\n]*'", "''", text)
        text = re.sub(r'"[^"\n]*"', '""', text)
        return "\n".join(line.split("#", 1)[0] for line in text.splitlines())

    def test_ascii_and_balanced(self):
        for name in self.SCRIPTS:
            code = self.code_only(self.read(name))
            for opener, closer in ("{}", "()", "[]"):
                self.assertEqual(code.count(opener), code.count(closer), "%s: unbalanced %s%s" % (name, opener, closer))

    def test_no_powershell_7_only_syntax(self):
        for name in self.SCRIPTS:
            code = self.code_only(self.read(name))
            self.assertNotIn("??", code, name)
            self.assertNotIn("?.", code, name)
            self.assertNotRegex(code, r"\s&&\s", name)
            self.assertNotRegex(code, r"\s\|\|\s", name)
            self.assertNotRegex(code, r"\?\s[^:\n]+\s:\s", name)  # ternary
            self.assertNotIn("-Parallel", code, name)

    def test_installer_contract(self):
        text = self.read("Install-Cybertron.ps1")
        for needle in ("[ValidateSet('wsl', 'ssh')]", "[string]$SshHost", "[string]$Distro = 'Cybertron'",
                       "'--install', '-d', $BaseDistro, '--name', $Name, '--no-launch'", "'--terminate', $Distro", "'--shutdown'",
                       "vm/provision.sh", "CreateShortcut", "config.json", "Set-StrictMode"):
            self.assertIn(needle, text)
        # the embedded bootstrap must be valid bash once extracted
        match = re.search(r"\$BootstrapScript = @'\n(.*?)\n'@", text, re.S)
        self.assertIsNotNone(match)
        if BASH:
            with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as handle:
                handle.write(match.group(1) + "\n")
            try:
                proc = subprocess.run([BASH, "-n", handle.name], stderr=subprocess.PIPE, universal_newlines=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
            finally:
                os.unlink(handle.name)

    def test_launcher_contract(self):
        text = self.read("Start-Cybertron.ps1")
        for needle in ("/api/auth", "'--app=' + $Url", "msedge.exe", "chrome.exe", "Start-Process $Url",
                       "--exec sleep infinity", "setup_required", "/etc/cybertron/setup-token"):
            self.assertIn(needle, text)

    def test_icon_is_a_valid_ico(self):
        data = (WINDOWS / "cybertron.ico").read_bytes()
        reserved, kind, count = struct.unpack("<HHH", data[:6])
        self.assertEqual((reserved, kind), (0, 1))
        self.assertGreaterEqual(count, 3)
        for index in range(count):
            entry = struct.unpack("<BBBBHHII", data[6 + 16 * index: 22 + 16 * index])
            size, offset = entry[6], entry[7]
            self.assertEqual(data[offset:offset + 8], b"\x89PNG\r\n\x1a\n")
            self.assertLessEqual(offset + size, len(data))


class TestAssetsAndDocs(unittest.TestCase):
    def test_wallpaper_svg(self):
        root = ET.parse(str(VM / "assets/wallpaper.svg")).getroot()
        self.assertTrue(root.tag.endswith("svg"))
        self.assertEqual(root.get("viewBox"), "0 0 1920 1200")
        text = (VM / "assets/wallpaper.svg").read_text().lower()
        self.assertIn("#00e5ff", text)
        self.assertIn("#ff8a00", text)

    def test_readmes_cover_the_required_topics(self):
        readme = (REPO / "README.md").read_text()
        for topic in ("DeepSeek", "Ollama", "OpenAI-compatible", "Install-Cybertron.ps1", "setup token",
                      "TAKE CONTROL", "IDENTITY.md", "Troubleshooting", "Security", "7717"):
            self.assertIn(topic, readme)
        windows = (WINDOWS / "README.md").read_text()
        for topic in ("WSL", "Hyper-V", "VMware", "VirtualBox", "Start-Cybertron.ps1", "-Mode ssh"):
            self.assertIn(topic, windows)


if __name__ == "__main__":
    unittest.main()
