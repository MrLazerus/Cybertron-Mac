"""Windows installer / launcher fixes (review findings 50, 51, 53, 54, 57).

The PowerShell logic itself is covered by windows/tests/*.ps1 (run on Windows);
here: static guarantees that hold on every platform, and the embedded Linux
bootstrap executed for real where GNU userland is available.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
WINDOWS = REPO / "windows"
BASH = shutil.which("bash")


def read(name):
    return (WINDOWS / name).read_text(encoding="ascii")


def strip_comments(text):
    text = re.sub(r"<#.*?#>", "", text, flags=re.S)
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def function_body(text, name):
    match = re.search(r"^function %s\b.*?^}" % re.escape(name), text, re.S | re.M)
    assert match, name
    return match.group(0)


def bootstrap_text():
    match = re.search(r"\$BootstrapScript = @'\n(.*?)\n'@", read("Install-Cybertron.ps1"), re.S)
    assert match
    return match.group(1) + "\n"


def gnu_userland():
    if not BASH or not sys.platform.startswith("linux"):
        return False
    try:
        return subprocess.run(["sed", "--version"], stdout=subprocess.PIPE, stderr=subprocess.PIPE).returncode == 0
    except OSError:
        return False


class TestInstallerNoWindowsDrives(unittest.TestCase):
    """#50 / #51 / #57: nothing may depend on /mnt/c or on wslpath output."""

    def setUp(self):
        self.text = read("Install-Cybertron.ps1")
        self.code = strip_comments(self.text)

    def test_no_drvfs_or_wslpath_dependency(self):
        self.assertNotIn("wslpath", self.code.lower())
        for line in self.code.splitlines():
            if "/mnt/" in line:
                # only explanatory messages may mention it
                self.assertRegex(line, r"^\s*('|\")", line)
        self.assertNotIn("/mnt/", bootstrap_text())

    def test_repository_is_streamed_over_stdin_through_cmd(self):
        body = function_body(self.text, "Send-RepoToDistro")
        self.assertIn("'tar.exe -cf - '", body)
        self.assertIn("> \"%CYBERTRON_TAR%\"", body)
        self.assertIn("'tar -xf - -C ' + $LinuxWork", body)
        self.assertIn("< \"%CYBERTRON_TAR%\"", body)
        self.assertIn("< \"%CYBERTRON_BOOT%\"", body)
        # binary data never goes through a PowerShell pipeline
        self.assertNotRegex(body, r"\|\s*(&\s*)?'?wsl")
        self.assertIn("cmd.exe", function_body(self.text, "Invoke-CmdLine"))
        # staging area inside the VM is root-only, not the world-writable /tmp or /var/tmp
        self.assertIn("$LinuxWork = '/opt/cybertron-src'", self.text)
        self.assertNotIn("/var/tmp", self.code)
        self.assertNotIn("/tmp/", bootstrap_text())

    def test_source_is_resent_for_the_retry_after_the_systemd_restart(self):
        body = function_body(self.text, "Invoke-WslProvision")
        self.assertIn("Send-RepoToDistro $Distro", body)
        install = function_body(self.text, "Install-ViaWsl")
        self.assertEqual(install.count("Invoke-WslProvision $distro $provisionArgs"), 2)

    def test_lockdown_is_verified_and_opt_out_is_explicit(self):
        self.assertIn("[switch]$KeepWindowsDrives", self.text)
        self.assertIn("$KeepDrivesOption = '--wsl-keep-windows-drives'", self.text)
        body = function_body(self.text, "Complete-WslLockdown")
        for needle in ("/etc/wsl.conf", "'drvfs', '/proc/mounts'", "WSLInterop", "'--terminate', $Distro"):
            self.assertIn(needle, body)
        self.assertIn("Complete-WslLockdown $distro $Settings", function_body(self.text, "Install-ViaWsl"))

    def test_console_and_wsl_encoding(self):
        for name in ("Install-Cybertron.ps1", "Start-Cybertron.ps1"):
            text = read(name)
            self.assertIn("$env:WSL_UTF8 = '1'", text, name)
            self.assertIn("[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)", text, name)
            self.assertIn("Replace([string][char]0, '')", text, name)  # UTF-16 answers of old wsl.exe
            first_wsl_call = text.index("'wsl.exe'")
            self.assertLess(text.index("$env:WSL_UTF8 = '1'"), first_wsl_call, name)


class TestDedicatedDistro(unittest.TestCase):
    """#53"""

    def setUp(self):
        self.text = read("Install-Cybertron.ps1")

    def test_default_is_a_dedicated_distribution(self):
        self.assertIn("[string]$Distro = 'Cybertron'", self.text)
        self.assertIn("$DefaultDistro = 'Cybertron'", self.text)
        self.assertIn("[string](Get-Setting $raw 'distro' 'Cybertron')", read("Start-Cybertron.ps1"))
        body = function_body(self.text, "New-GridDistro")
        self.assertIn("'--install', '-d', $BaseDistro, '--name', $Name, '--no-launch'", body)
        self.assertIn("Test-WslSupportsName $WslVersion", body)
        self.assertIn("System.Version(2, 4, 4)", self.text)

    def test_existing_base_distro_is_never_exported_or_unregistered(self):
        body = function_body(self.text, "New-GridDistro")
        guard = body.index("if (Test-DistroInstalled $BaseDistro) {")
        stop = body.index("Stop-Install", guard)
        for destructive in ("'--export'", "'--import'", "'--unregister'"):
            self.assertGreater(body.index(destructive), stop, destructive)
        # the only other unregister is the explicit, guarded uninstall
        self.assertEqual(self.text.count("'--unregister'"), 2)
        uninstall = function_body(self.text, "Uninstall-FromWsl")
        self.assertLess(uninstall.index("if (-not $dedicated) {"), uninstall.index("'--unregister'"))

    def test_foreign_distro_needs_force_before_anything_changes(self):
        install = function_body(self.text, "Install-ViaWsl")
        self.assertLess(install.index("Assert-DistroUsable $distro"), install.index("Set-DistroVersion2 $distro"))
        self.assertLess(install.index("Assert-DistroUsable $distro"), install.index("Save-GridConfig"))
        guard = function_body(self.text, "Assert-DistroUsable")
        for needle in ("$DedicatedMarker", "'/etc/cybertron'", "if (-not $Forced) {", "-Force"):
            self.assertIn(needle, guard)
        self.assertNotIn("Read-Host", self.text)  # fails closed, also without a console

    def test_full_shutdown_only_when_nothing_else_runs(self):
        body = function_body(self.text, "Restart-Distro")
        self.assertLess(body.index("Get-RunningDistros"), body.index("'--shutdown'"))
        self.assertLess(body.index("Stop-Install"), body.index("'--shutdown'"))

    def test_uninstall_exists(self):
        for needle in ("[switch]$Uninstall", "[switch]$RemoveDistro", "'--uninstall'",
                       "sudo bash /opt/cybertron/vm/provision.sh --uninstall"):
            self.assertIn(needle, self.text)
        body = function_body(self.text, "Remove-WindowsSide")
        self.assertNotIn("-Recurse", body)  # never deletes the distribution's disk below the app folder


class TestRerunKeepsSettings(unittest.TestCase):
    """#54"""

    def setUp(self):
        self.text = read("Install-Cybertron.ps1")

    def test_saved_settings_are_loaded_and_explicit_options_win(self):
        self.assertIn("$PSBoundParameters", self.text)
        main = function_body(self.text, "Invoke-Main")
        self.assertIn("Read-SavedSettings $ConfigPath", main)
        self.assertIn("Resolve-InstallSettings $BoundParameters $saved", main)
        config = function_body(self.text, "ConvertTo-ConfigObject")
        for key in ("mode", "distro", "sshHost", "sshPort", "address", "port", "withNode", "keepWindowsDrives",
                    "createdDistro"):
            self.assertRegex(config, r"\b%s\s+=" % key)

    def test_port_is_only_forced_when_given(self):
        body = function_body(self.text, "Get-ProvisionArgs")
        self.assertIn("if ($Settings.portExplicit) { $list += @('--port', [string]$Settings.port) }", body)
        self.assertIn("CYBERTRON_PORT", function_body(self.text, "Get-WslServerPort"))

    def test_autostart_is_not_removed_by_a_plain_rerun(self):
        self.assertIn("[switch]$NoAutostart", self.text)
        body = function_body(self.text, "Install-WindowsSide")
        self.assertIn("if ($action -eq 'remove' -and $hasStartup) {", body)
        self.assertEqual(body.count("Remove-Item"), 1)
        action = function_body(self.text, "Get-AutostartAction")
        self.assertIn("if ($wantOn -or $ShortcutExists) { return 'create' }", action)

    def test_keepalive_records_its_distribution(self):
        text = read("Start-Cybertron.ps1")
        start = function_body(text, "Start-KeepAlive")
        self.assertIn("-Value @([string]$process.Id, $Distro)", start)
        self.assertIn("Test-KeepAliveStale", start)
        self.assertIn("Stop-KeepAlive", start)
        self.assertNotIn("--terminate", start)  # the other distribution itself is left alone


class TestUnrecognisedInstallation(unittest.TestCase):
    """An installation this build does not recognise: vm/provision.sh refuses it before it changes anything
    (layout guard). The installer only has to show that message and stop, as for any provisioning
    error; it keeps no upgrade logic of its own."""

    def setUp(self):
        self.text = read("Install-Cybertron.ps1")

    def test_provisioning_output_reaches_the_user(self):
        # streamed, not captured: provision.sh's own message is on screen
        self.assertIn("Invoke-Streamed 'wsl.exe' $command", function_body(self.text, "Invoke-WslProvision"))
        ssh = function_body(self.text, "Install-ViaSsh")
        self.assertIn("$code = Invoke-Streamed 'ssh.exe' @('-t', '-p', $sshPort, $sshHost, $remote)", ssh)
        wsl = function_body(self.text, "Install-ViaWsl")
        for body in (ssh, wsl):
            self.assertIn('Stop-Install "Provisioning failed (exit code $code). The error is in the output above', body)
        # a failed provisioning creates no shortcuts and removes nothing
        main = function_body(self.text, "Invoke-Main")
        self.assertLess(main.index("Install-ViaWsl $settings"), main.index("Install-WindowsSide $result"))

    def test_no_upgrade_logic_in_the_installer(self):
        for needle in ("upgradeFrom", "Legacy", "Assert-UpgradeConfirmed"):
            self.assertNotIn(needle, self.text)
        self.assertIn("does not recognise", self.text)

    def test_flow_test_covers_an_unrecognised_installation(self):
        flow = (WINDOWS / "tests" / "Test-InstallFlow.ps1").read_text(encoding="ascii")
        for needle in ("10 stops with provision.sh output above", "10 the grid is still there",
                       "10b uninstall still works", "11b unrecognised installation in the VM"):
            self.assertIn(needle, flow)


class TestPackedFiles(unittest.TestCase):
    """From a git checkout nothing that git ignores is packed: programs can read the installed code.
    vm/source-files.sh does the same on the other systems (tests/test_source_files.py). The behaviour
    is covered by windows/tests/Test-CybertronScripts.ps1 (run on Windows)."""

    def setUp(self):
        self.text = read("Install-Cybertron.ps1")

    def test_both_modes_pack_only_that_folder(self):
        for name in ("Send-RepoToDistro", "Install-ViaSsh"):
            lines = [line for line in function_body(self.text, name).splitlines() if re.search(r"tar\.exe -cz?f - ", line)]
            self.assertEqual(len(lines), 1, name)
            self.assertTrue(lines[0].endswith(" (Get-PackFolder $RepoRoot $stage)"), lines[0])

    def test_same_question_to_git_as_on_the_other_systems(self):
        body = function_body(self.text, "Get-PackFolder")
        script = (REPO / "vm" / "source-files.sh").read_text()
        for needle in ("ls-files -z --full-name --cached --others --exclude-standard",
                       "--no-optional-locks -c core.fsmonitor=false", "vm/provision.sh",
                       "so files that git ignores are copied to the grid too"):
            self.assertIn(needle, body)
            self.assertIn(needle, script)
        # the names never go through a PowerShell 5.1 pipeline, which would re-encode them
        self.assertIn('> "%CYBERTRON_LIST%"\' $Root', body)
        self.assertEqual(body.count("return $Root"), 2)

    def test_powershell_tests_cover_it(self):
        unit = (WINDOWS / "tests" / "Test-CybertronScripts.ps1").read_text(encoding="ascii")
        for needle in ("pack: no checkout", "pack: what git ignores", "pack: git refuses"):
            self.assertIn(needle, unit)
        flow = (WINDOWS / "tests" / "Test-InstallFlow.ps1").read_text(encoding="ascii")
        for needle in ("13 wsl: only what git lists is packed", "13b ssh: the same"):
            self.assertIn(needle, flow)


class TestVersionOptions(unittest.TestCase):
    """The installer tells provision.sh the commit, its own version and, only when the user asked for
    it, --allow-downgrade. The behaviour is covered by windows/tests/*.ps1 (run on Windows)."""

    OPTIONS = ("--source-commit", "--launcher", "--allow-downgrade")

    def setUp(self):
        self.text = read("Install-Cybertron.ps1")

    def test_each_option_is_passed_only_to_a_provision_sh_that_has_it(self):
        body = function_body(self.text, "Get-VersionArgs")
        provision = (REPO / "vm" / "provision.sh").read_text()
        for option in self.OPTIONS:
            self.assertIn("Test-ProvisionOption $ProvisionText '%s'" % option, body)
            self.assertIn("        %s)" % option, provision)
        self.assertIn("$ProvisionText.Contains($Option + ')')", function_body(self.text, "Test-ProvisionOption"))
        self.assertIn("'windows:' + $Version", body)

    def test_both_modes_use_them(self):
        self.assertIn("Get-VersionArgs $text", function_body(self.text, "Get-AllProvisionArgs"))
        for name in ("Install-ViaWsl", "Install-ViaSsh"):
            self.assertIn("$provisionArgs = @(Get-AllProvisionArgs $Settings)", function_body(self.text, name))

    def test_values_are_plain_words_on_the_remote_command_line(self):
        """\\z, not $: in .NET, $ also matches before a line break at the end."""
        body = function_body(self.text, "Get-VersionArgs")
        patterns = re.findall(r"-cmatch '([^']*)'", body)
        self.assertEqual(len(patterns), 2)
        for pattern in patterns:
            self.assertTrue(pattern.startswith("^") and pattern.endswith(r"\z"), pattern)
            regex = re.compile(pattern.replace(r"\z", r"\Z"))
            for bad in ("", "a b", "1;x", "$(x)", "1\n", '1"', "1'", "1|x", "1&x"):
                self.assertIsNone(regex.search(bad), (pattern, bad))

    def test_downgrade_is_asked_for_and_never_remembered(self):
        self.assertIn("[switch]$AllowDowngrade", self.text)
        self.assertIn(".PARAMETER AllowDowngrade", self.text)
        for name in ("ConvertTo-ConfigObject", "ConvertTo-SavedSettings", "Resolve-InstallSettings", "Invoke-Main"):
            self.assertNotIn("Downgrade", function_body(self.text, name))
        readme = " ".join((WINDOWS / "README.md").read_text(encoding="utf-8").split())
        for needle in ("-AllowDowngrade", "Do not change the grid by hand while an update is running"):
            self.assertIn(needle, readme)

    def test_powershell_tests_cover_them(self):
        unit = (WINDOWS / "tests" / "Test-CybertronScripts.ps1").read_text(encoding="ascii")
        flow = (WINDOWS / "tests" / "Test-InstallFlow.ps1").read_text(encoding="ascii")
        for needle in ("version args: older provision.sh", "repo commit: changed file"):
            self.assertIn(needle, unit)
        for needle in ("12b wsl: downgrade on request", "12c the request is not remembered", "12e ssh: same options"):
            self.assertIn(needle, flow)


class TestMatchesVariable(unittest.TestCase):
    """-match and -notmatch both replace $Matches when the pattern is found. A -notmatch between a -match
    and the use of its groups therefore empties them, but only for some inputs: an NVIDIA card with NVIDIA
    in its name was read as having 0 GB."""

    def test_groups_are_read_before_the_next_comparison(self):
        seen = 0
        for path in sorted(WINDOWS.glob("*.ps1")):
            last = None
            for line in strip_comments(path.read_text(encoding="ascii")).splitlines():
                found = re.findall(r"\s-[ci]?((?:not)?match)\s|\$(Matches)\[", line)
                for operator, group in found:
                    if group:
                        seen += 1
                        self.assertEqual(last, "match", "%s: %s" % (path.name, line.strip()))
                    else:
                        last = operator
        self.assertGreater(seen, 5)


class TestPowerShellTestScripts(unittest.TestCase):
    def test_expected_tar_excludes_are_those_of_the_installer(self):
        match = re.search(r"^\$TarExcludes = @\((.*)\)$", read("Install-Cybertron.ps1"), re.M)
        patterns = re.findall(r"'([^']*)'", match.group(1))
        self.assertIn(".env", patterns)
        expected = " ".join("--exclude " + pattern for pattern in patterns)
        unit = (WINDOWS / "tests" / "Test-CybertronScripts.ps1").read_text(encoding="ascii")
        self.assertEqual(re.findall(r"^Check 'tar excludes' \(Get-TarExcludeArguments\) '([^']*)'$", unit, re.M), [expected])

    def test_present_ascii_and_referenced(self):
        readme = (WINDOWS / "README.md").read_text()
        for name in ("Test-CybertronScripts.ps1", "Test-InstallFlow.ps1"):
            text = (WINDOWS / "tests" / name).read_text(encoding="ascii")
            self.assertIn("Install-Cybertron.ps1", text)
            self.assertIn(name, readme)

    def test_scripts_can_be_dot_sourced_without_running(self):
        for name in ("Install-Cybertron.ps1", "Start-Cybertron.ps1"):
            text = read(name)
            guard = text.index("if ($MyInvocation.InvocationName -eq '.') { return }")
            exits = [m.start() for m in re.finditer(r"^\s*exit \S+\s*$", text, re.M)]
            self.assertTrue(exits, name)
            # (the installer's embedded bash bootstrap has its own "exit" lines)
            ps_exits = [pos for pos in exits if "$BootstrapScript = @'" not in text[:pos] or "\n'@" in text[:pos]]
            self.assertTrue(all(pos > guard for pos in ps_exits), name)


class TestReadme(unittest.TestCase):
    def test_windows_readme_matches_the_behaviour(self):
        text = (WINDOWS / "README.md").read_text()
        for needle in ("Cybertron", "-Force", "-KeepWindowsDrives", "-NoAutostart", "-Uninstall", "-RemoveDistro",
                       "wsl --update", "read and **write**", "config.json"):
            self.assertIn(needle, text)
        self.assertNotIn("the installer needs `/mnt/c`", text)
        self.assertNotIn("-Distro MyUbuntu", text)


@unittest.skipUnless(BASH, "bash not available")
class TestBootstrapScript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ct-bootstrap-")
        self.boot = os.path.join(self.tmp, "bootstrap.sh")
        with open(self.boot, "w", newline="\n") as handle:
            handle.write(bootstrap_text())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_boot(self, *args):
        return subprocess.run([BASH, self.boot] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True)

    def test_syntax_and_usage_errors(self):
        self.assertEqual(subprocess.run([BASH, "-n", self.boot]).returncode, 0)
        self.assertEqual(self.run_boot().returncode, 1)
        proc = self.run_boot("wat", os.path.join(self.tmp, "nothing"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("unknown mode", proc.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "nothing")))

    def test_incomplete_source_is_reported_and_removed(self):
        work = os.path.join(self.tmp, "src")
        os.makedirs(work)
        proc = self.run_boot("staged", work)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("did not arrive completely", proc.stderr)
        self.assertFalse(os.path.exists(work))

    @unittest.skipUnless(gnu_userland(), "needs GNU sed/find (the bootstrap only ever runs on Ubuntu)")
    def test_staged_run_normalises_crlf_passes_options_and_cleans_up(self):
        work = os.path.join(self.tmp, "src")
        os.makedirs(os.path.join(work, "vm", "systemd"))
        os.makedirs(os.path.join(work, "web"))
        out = os.path.join(self.tmp, "out")
        os.makedirs(out)
        provision = ("#!/bin/bash\r\n"
                     "here=\"$(cd \"$(dirname \"$0\")\" && pwd)\"\r\n"
                     "printf '%s\\n' \"$@\" > \"$CY_OUT/args\"\r\n"
                     "cp \"$here/gridctl\" \"$here/systemd/x.service\" \"$here/../web/app.js\" \"$here/../web/logo.png\" \"$CY_OUT/\"\r\n"
                     "exit \"${CY_RC:-0}\"\r\n")
        binary = bytes(range(256)) + b"line\r\n\x00more\r\n"
        for rel, data in (("vm/provision.sh", provision.encode()), ("vm/gridctl", b"#!/usr/bin/env python3\r\nx = 1\r\n"),
                          ("vm/systemd/x.service", b"[Unit]\r\nDescription=x\r\n"), ("web/app.js", b"a\r\nb\r\n"),
                          ("web/logo.png", binary)):
            with open(os.path.join(work, rel), "wb") as handle:
                handle.write(data)
        env = dict(os.environ, CY_OUT=out, CY_RC="0")
        proc = subprocess.run([BASH, self.boot, "staged", work, "--port", "7800", "--with-node"], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(Path(out, "args").read_text().split(), ["--port", "7800", "--with-node"])
        self.assertEqual(Path(out, "gridctl").read_bytes(), b"#!/usr/bin/env python3\nx = 1\n")
        self.assertEqual(Path(out, "x.service").read_bytes(), b"[Unit]\nDescription=x\n")
        self.assertEqual(Path(out, "app.js").read_bytes(), b"a\nb\n")
        self.assertEqual(Path(out, "logo.png").read_bytes(), binary)  # binary files are not rewritten
        self.assertFalse(os.path.exists(work))  # source tree removed afterwards

        # the exit code of provision.sh (3 = "restart the distribution") is passed through
        os.makedirs(os.path.join(work, "vm"))
        Path(work, "vm", "provision.sh").write_text("exit 3\n")
        Path(work, "vm", "gridctl").write_text("x\n")
        proc = subprocess.run([BASH, self.boot, "staged", work], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(proc.returncode, 3)
        self.assertFalse(os.path.exists(work))


if __name__ == "__main__":
    unittest.main()
