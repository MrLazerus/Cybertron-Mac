"""Programs get no GPU and no other device of the machine (SPEC section 14): the device rule and the private /dev of the
two program units, the fallback when the private /dev does not work, the GPU keys of WSL, and that nothing in the
repository hands a GPU on. No real systemd here: what the kernel does with the units is not tested."""
from __future__ import annotations

import configparser
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from release_support import needs_ssh_keygen
from test_vm_gridctl import GridctlCase, load_module
from test_vm_scripts import read_unit, values
from update_support import NEW, Grid

REPO = Path(__file__).resolve().parent.parent
VM = REPO / "vm"
BASH = shutil.which("bash")
PROGRAM_UNITS = ("cybertron-desktop@.service", "cybertron-programd@.service")
SEEN = ["fd", "full", "log", "null", "ptmx", "pts", "random", "shm", "stderr", "stdin", "stdout", "tty", "urandom", "zero"]


class UnitTests(unittest.TestCase):
    def test_exactly_these_devices(self):
        for name in PROGRAM_UNITS:
            unit = read_unit(name)
            self.assertEqual(values(unit, "Service", "DevicePolicy"), ["closed"], name)
            self.assertEqual(values(unit, "Service", "DeviceAllow"), [
                "/dev/null rw", "/dev/zero rw", "/dev/full rw", "/dev/random rw", "/dev/urandom rw", "/dev/tty rw",
                "/dev/ptmx rw", "char-pts rw"], name)

    def test_both_units_are_the_same(self):
        """The browser is started from either of them."""
        desktop, programd = map(read_unit, PROGRAM_UNITS)
        for key in ("DevicePolicy", "DeviceAllow", "BindPaths", "InaccessiblePaths"):
            self.assertEqual(values(desktop, "Service", key), values(programd, "Service", key), key)

    def test_a_missing_folder_never_stops_a_unit(self):
        for name in PROGRAM_UNITS:
            for path in values(read_unit(name), "Service", "BindPaths"):
                self.assertTrue(path.startswith("-") or path.endswith(":/tmp"), path)

    def test_the_folder_matches_the_rule(self):
        module = load_module()
        allowed = {value.split()[0] for value in values(read_unit(PROGRAM_UNITS[0]), "Service", "DeviceAllow")}
        self.assertEqual({"/dev/" + name for name in module.DEV_NODES}, allowed - {"char-pts"})
        self.assertEqual(sorted([*module.DEV_NODES, *module.DEV_LINKS, *module.DEV_FOLDERS]), SEEN)


class DevicesCase(unittest.TestCase):
    """gridctl with made-up answers of the trial."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "etc/cybertron/programs").mkdir(parents=True)
        (self.root / "etc/cybertron/programs/scout.conf").write_text("DISPLAY_NUM=10\nCDP_PORT=9310\nGEOMETRY=1440x900\nINTERNET=on\n")
        self.module = load_module(self.root)
        self.dev = self.root / "var/lib/cybertron-dev"
        self.trials = []

    def check(self, *answers, control=True):
        """answers: what the trials say, one after the other."""
        left = list(answers)

        def trial():
            self.trials.append((self.dev / ".trial").is_dir())
            return left.pop(0)
        with mock.patch.object(self.module, "devices_trial", trial), \
                mock.patch.object(self.module, "make_control", lambda: control):
            result = self.module.cmd_devices_check()
        self.assertEqual(left, [])
        self.assertEqual([path.name for path in self.dev.glob(".[tcn]*")], [])      # nothing of the trial stays
        return result

    def answer(self, **changes):
        return {"problems": [], "seen": list(SEEN), "gpu": [], "control": "EPERM", **changes}


class FallbackTests(DevicesCase):
    def test_both_layers(self):
        result = self.check(self.answer())
        self.assertEqual((result["rule"], result["private"]), ("on", True))
        self.assertEqual(result["summary"], "closed for programs (device rule and a private /dev)")
        self.assertEqual(self.trials, [True])
        self.assertEqual(sorted(os.listdir(self.dev / "scout")), SEEN)
        self.assertEqual(os.readlink(self.dev / "scout/fd"), "/proc/self/fd")

    def test_the_rule_alone(self):
        """The trial that fails is repeated without the folder, and then no program has one."""
        other = self.answer(seen=SEEN + ["dxg", "sda"])
        for first, reason in (({}, "the trial did not run"), (self.answer(problems=["terminal: ENODEV"]), "terminal: ENODEV"),
                              (other, "the trial still saw another /dev")):
            with self.subTest(reason):
                self.trials.clear()
                result = self.check(first, other)
                self.assertEqual(self.trials, [True, False])
                self.assertEqual((result["rule"], result["private"]), ("on", False))
                self.assertIn("closed by the device rule alone", result["summary"])
                self.assertIn(reason, result["summary"])
                self.assertFalse((self.dev / "scout").exists())

    def test_the_private_dev_alone(self):
        result = self.check(self.answer(control="open"))
        self.assertEqual((result["rule"], result["private"]), ("off", True))
        self.assertIn("does not enforce the device rule", result["summary"])

    def test_nothing_is_claimed_that_was_not_seen(self):
        open_ = self.answer(control="open")
        for answers, control, rule, words in (
                (({}, {}), True, "unknown", "NOT CONFIRMED"), (({}, open_), True, "off", "NOT CLOSED"),
                ((self.answer(),), False, "unknown", "could not be checked"),
                ((self.answer(control="EACCES"),), True, "unknown", "could not be checked"),        # of file modes, not of the rule
                ((self.answer(gpu=["/dev/dxg"]),), True, "on", "NOT CLOSED")):
            with self.subTest(words, rule=rule):
                result = self.check(*answers, control=control)
                self.assertEqual(result["rule"], rule)
                self.assertIn(words, result["summary"])
        self.assertEqual(self.module.devices_summary({}), "not checked yet")
        broken = self.check({}, self.answer(problems=["terminal: EPERM"]))
        self.assertIn("programs may miss something they need (terminal: EPERM)", broken["summary"])

    def test_the_folder_cannot_be_made(self):
        with mock.patch.object(self.module, "make_node", mock.Mock(side_effect=PermissionError(1, "Operation not permitted"))):
            result = self.check(self.answer(seen=SEEN + ["sda"]))
        self.assertEqual(self.trials, [False])
        self.assertEqual((result["rule"], result["private"]), ("on", False))

    def test_a_program_starts_without_the_folder_when_it_breaks_later(self):
        self.check(self.answer())
        shutil.rmtree(self.dev / "scout")
        with mock.patch.object(self.module, "make_node", mock.Mock(side_effect=OSError(28, "No space left on device"))):
            self.module.cmd_desktop("start", "scout")
        self.assertIn("systemctl start cybertron-desktop@scout.service", self.module.COMMANDS_LOG)
        self.assertFalse((self.dev / "scout").exists())

    def test_the_folder_of_a_running_desktop_is_never_emptied(self):
        self.check(self.answer())
        first = os.stat(self.dev / "scout").st_ino
        self.module.cmd_desktop("start", "scout")
        self.module.cmd_firewall_check()
        self.assertEqual(os.stat(self.dev / "scout").st_ino, first)     # a good one stays
        os.unlink(self.dev / "scout/null")
        self.module.cmd_firewall_check()
        self.assertEqual(sorted(os.listdir(self.dev / "scout")), SEEN)
        old = {os.stat(path).st_ino: path for path in self.dev.glob(".old-scout-*")}
        self.assertIn("zero", os.listdir(old[first]))                   # aside, with what was in it
        self.module.cmd_desktop("restart", "scout")
        self.assertEqual(len(list(self.dev.glob(".old-scout-*"))), 2)
        self.check({}, self.answer(seen=SEEN + ["sda"]))                # and when the check fails later
        self.assertFalse((self.dev / "scout").exists())
        self.assertEqual(len(list(self.dev.glob(".old-scout-*"))), 3)

    def test_a_deleted_program_leaves_none(self):
        self.check(self.answer())
        self.module.cmd_program_delete("scout")
        self.assertFalse((self.dev / "scout").exists())


class TrialTests(DevicesCase):
    def test_it_uses_what_the_unit_says(self):
        units = self.root / "etc/systemd/system"
        units.mkdir(parents=True)
        shutil.copy(VM / "systemd" / PROGRAM_UNITS[1], units)
        calls = []

        def run(cmd, **_):
            calls.append(cmd)
            return 0, "a line of something else\n" + json.dumps(self.answer()) + "\n", ""
        with mock.patch.object(self.module, "run", run):
            self.assertEqual(self.module.devices_trial(), self.answer())
        command = calls[0]
        self.assertEqual(command[0], "systemd-run")
        self.assertEqual(command[-2:], ["/opt/cybertron/vm/gridctl", "devices-probe"])
        given = [command[place + 1] for place, word in enumerate(command) if word == "-p"]
        unit = read_unit(PROGRAM_UNITS[1])
        for key in ("DevicePolicy", "DeviceAllow", "InaccessiblePaths"):
            self.assertEqual([item.partition("=")[2] for item in given if item.startswith(key + "=")], values(unit, "Service", key))
        self.assertIn("BindPaths=-/var/lib/cybertron-dev/.trial:/dev", given)
        self.assertIn("User=cybertron", given)
        self.assertNotIn("%", " ".join(given))
        self.assertNotIn(":/tmp", " ".join(given))
        for output in ("", "no json", "[]", "{}", '{"problems": 1, "seen": []}'):
            with mock.patch.object(self.module, "run", lambda cmd, output=output, **_: (1, output, "")):
                self.assertEqual(self.module.devices_trial(), {}, output)

    def test_an_old_unit_is_not_tried(self):
        """Without the device rule in the unit the trial would say nothing about the programs."""
        units = self.root / "etc/systemd/system"
        units.mkdir(parents=True)
        (units / PROGRAM_UNITS[1]).write_text("[Service]\nUser=program-%i\n")
        with mock.patch.object(self.module, "run", mock.Mock(side_effect=AssertionError)):
            self.assertEqual(self.module.devices_trial(), {})

    def test_a_wrong_device_is_noticed(self):
        """With real numbers instead of the placeholders of a dry run."""
        path = self.dev / "x"
        path.parent.mkdir(parents=True)
        self.module.fill_dev(str(path))
        self.assertEqual(self.module.dev_fault(str(path)), "")
        with mock.patch.object(self.module, "DRY", False):
            self.assertEqual(self.module.dev_fault(str(path)), "null is not the device it should be")
        os.unlink(path / "log")
        os.symlink("/elsewhere", path / "log")
        self.assertEqual(self.module.dev_fault(str(path)), "log points somewhere else")
        self.assertNotEqual(self.module.dev_fault(str(self.dev / "none")), "")


class CommandTests(GridctlCase):
    def test_without_systemd(self):
        self.ok("program-create", "scout", "10")
        self.assertEqual(self.ok("devices")["summary"], "not checked yet")
        self.assertFalse((self.root / "var/lib/cybertron-dev/scout").exists())
        result = self.ok("devices-check")
        self.assertEqual((result["rule"], result["private"]), ("unknown", False))
        self.assertIn("NOT CONFIRMED", self.ok("devices")["summary"])
        self.assertEqual(self.run_ctl("devices", "x")[0], 2)

    def test_only_the_probe_runs_without_root(self):
        if os.geteuid() == 0:
            self.skipTest("running as root")
        self.assertIn("root", self.fails("devices", dry=False))
        self.assertIn("root", self.fails("devices-check", dry=False))
        found = self.ok("devices-probe", dry=False)
        self.assertEqual(set(found), {"problems", "seen", "gpu", "control"})
        self.assertNotIn("terminal", " ".join(found["problems"]))
        self.assertEqual(found["control"], "ENOENT")

    def test_programs_are_in_no_gpu_group(self):
        commands = self.ok("program-create", "scout", "10")["commands"]
        line = next(command for command in commands if command.startswith("useradd"))
        self.assertEqual(re.findall(r"--groups (\S+)", line), ["cybertron-programs"])
        self.assertNotRegex((VM / "gridctl").read_text() + (VM / "provision.sh").read_text(),
                            r"(usermod|gpasswd|adduser)[^\n]*\b(video|render)\b")


@unittest.skipUnless(BASH, "bash not available")
class GateTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dev = Path(folder.name) / "a dev"
        (self.dev / "dri").mkdir(parents=True)

    def gate(self):
        return subprocess.run([BASH, str(VM / "session/device-gate.sh"), str(self.dev)], capture_output=True, text=True)

    def test_only_a_gpu_that_can_be_opened_stops_a_desktop(self):
        (self.dev / "null").write_text("")
        self.assertEqual(self.gate().returncode, 0)
        for name in ("dxg", "kfd", "nvidia0", "nvidiactl", "dri/renderD128"):
            with self.subTest(name):
                node = self.dev / name
                node.write_text("")
                done = self.gate()
                self.assertEqual(done.returncode, 77)
                self.assertIn("This desktop was not started, because programs could reach the computer's devices.", done.stderr)
                if os.geteuid() != 0:
                    node.chmod(0)
                    self.assertEqual(self.gate().returncode, 0)
                node.unlink()

    def test_both_units_ask_first(self):
        for name, work in (("desktop-session.sh", 'Xtigervnc ":${DISPLAY_NUM}"'), ("programd-run.sh", "while [ ! -s")):
            text = (VM / "session" / name).read_text()
            self.assertLess(text.index('\n/opt/cybertron/vm/session/device-gate.sh\nif [ "$?" -eq 77 ]; then exit 77; fi\n'),
                            text.index("\n" + work), name)


@unittest.skipUnless(BASH and shutil.which("awk"), "bash or awk not available")
class WslTests(unittest.TestCase):
    def block(self, before, *, keep=0, flag=False):
        """The part of provision.sh that writes the two keys, on a file of ours."""
        text = (VM / "provision.sh").read_text()
        function = text[text.index("# >>> wsl_conf_set"):text.index("# <<< wsl_conf_set")]
        start = text.index('    wsl_gpu_before="$(cat /etc/wsl.conf)"')
        end = "WSL_GPU_CHANGED=1; fi\n"
        part = text[start:text.index(end, start) + len(end)]
        with tempfile.TemporaryDirectory() as folder:
            conf = Path(folder) / "wsl.conf"
            conf.write_text(before)
            if flag:
                (Path(folder) / "allow-wsl-gpu").write_text("")
            script = "set -eu\nETC_DIR=%s\nOPT_WSL_KEEP_GPU=%d\nWSL_GPU_CHANGED=0\n%s\n%s\necho $WSL_GPU_CHANGED\n" % (
                folder, keep, function, part.replace("/etc/wsl.conf", str(conf)))
            changed = []
            for _ in range(2):
                done = subprocess.run([BASH, "-c", script], capture_output=True, text=True)
                self.assertEqual(done.returncode, 0, done.stderr)
                changed.append(done.stdout.strip())
            self.assertEqual(changed[1], "0")       # the second time there is nothing to do
            return conf.read_text(), changed[0]

    def parse(self, text):
        parser = configparser.ConfigParser(interpolation=None, strict=True)
        parser.optionxform = str
        parser.read_string(text)
        return {name: dict(parser[name]) for name in parser.sections()}

    def test_other_keys_stay(self):
        before = ("# mine\n[automount]\nenabled=false\noptions=\"metadata\"\nldconfig = true\n[user]\ndefault=me\n"
                  "[gpu]\nother=1\n[network]\nhostname=box\n")
        text, changed = self.block(before)
        self.assertEqual(self.parse(text), {
            "automount": {"enabled": "false", "options": '"metadata"', "ldconfig": "false"}, "user": {"default": "me"},
            "gpu": {"other": "1", "enabled": "false"}, "network": {"hostname": "box"}})
        self.assertIn("# mine", text)
        self.assertEqual(changed, "1")
        self.assertEqual(self.parse(self.block("")[0]), {"automount": {"ldconfig": "false"}, "gpu": {"enabled": "false"}})

    def test_kept_on_purpose(self):
        for given in ({"keep": 1}, {"flag": True}):
            text, _ = self.block("[gpu]\nenabled=false\n", **given)
            self.assertEqual(self.parse(text), {"automount": {"ldconfig": "true"}, "gpu": {"enabled": "true"}})

    def test_status(self):
        with tempfile.TemporaryDirectory() as folder:
            module = load_module(folder)
            conf = Path(folder) / "etc/wsl.conf"
            conf.parent.mkdir()
            with mock.patch.object(module, "is_wsl", lambda: True):
                self.assertEqual(module.cmd_devices()["wsl"], {"kept": False, "libraries_off": False, "gpu_off": False})
                conf.write_text("[interop]\nldconfig=false\nenabled=false\n")       # the right words in the wrong section
                self.assertEqual(module.cmd_devices()["wsl"], {"kept": False, "libraries_off": False, "gpu_off": False})
                conf.write_text("[Automount]\r\nldconfig = False\r\n[gpu]\n#enabled=true\nenabled=false\n")
                self.assertEqual(module.cmd_devices()["wsl"], {"kept": False, "libraries_off": True, "gpu_off": True})
            self.assertNotIn("wsl", module.cmd_devices())


class ProvisionTests(unittest.TestCase):
    def test_checked_before_programs_and_reported(self):
        text = (VM / "provision.sh").read_text()
        places = [text.index(part) for part in (
            "\nsystemctl daemon-reload\n", '"$INSTALL_DIR/vm/gridctl" devices-check', "systemctl restart cybertron-firewall.service",
            "systemctl try-restart 'cybertron-programd@*.service'", "# 5. report", 'echo "  GPU and devices:  ')]
        self.assertEqual(places, sorted(places))
        self.assertIn("/var/lib/cybertron-dev", text[text.index("do_uninstall() {"):text.index("\n}\n", text.index("do_uninstall() {"))])

    @unittest.skipUnless(BASH, "bash not available")
    def test_the_report_finds_the_sentence(self):
        text = (VM / "provision.sh").read_text()
        line = next(line for line in text.splitlines() if line.startswith("DEVICES_SUMMARY="))
        module = load_module()
        sentence = module.devices_summary({"private": False, "rule": "on", "reason": "terminal: ENODEV"})
        answer = json.dumps({"checked_at": None, "summary": sentence, "restart": [], "wsl": {"kept": False}}, sort_keys=True)
        done = subprocess.run([BASH, "-c", 'DEVICES_JSON="$1"\n%s\necho "$DEVICES_SUMMARY"' % line, "x", answer],
                              capture_output=True, text=True)
        self.assertEqual(done.stdout.strip(), sentence)


@needs_ssh_keygen
class RollbackTests(unittest.TestCase):
    def test_the_old_unit_files_come_back(self):
        """Also when the new version had made the private /dev and the answer of its check: the old units use neither."""
        folder = tempfile.TemporaryDirectory(prefix="ct-devices-")
        self.addCleanup(folder.cleanup)
        machine = Grid(Path(folder.name)).machine(broken={NEW})
        self.addCleanup(shutil.rmtree, machine.root, True)
        units = machine.root / "etc/systemd/system"
        before = {name: (units / name).read_bytes() for name in PROGRAM_UNITS}
        wsl = (machine.root / "etc/wsl.conf").read_bytes()
        during = {}

        def change():
            (machine.root / "etc/cybertron/allow-wsl-gpu").write_text("")
            (machine.root / "etc/cybertron/program-devices.json").write_text('{"private": true}\n')
            (machine.root / "var/lib/cybertron-dev/scout").mkdir(parents=True)
        machine.during_provision = change
        go_back = machine.module.Updater.roll_back

        def look(updater, reason):
            for name in PROGRAM_UNITS:          # as the real provision.sh installs them
                shutil.copy(VM / "systemd" / name, units / name)
                during[name] = (units / name).read_bytes()
            go_back(updater, reason)
        # The old provision.sh writes its own files again at the end, so look at them before that.
        restored = {}
        start_old = machine.module.Updater.start_old

        def see(updater):
            restored.update({name: (units / name).read_bytes() for name in PROGRAM_UNITS})
            start_old(updater)
        with mock.patch.object(machine.module.Updater, "roll_back", look), \
                mock.patch.object(machine.module.Updater, "start_old", see):
            self.assertEqual(machine.upgrade()["state"], "rolled_back")
        self.assertIn(b"DevicePolicy=closed", during[PROGRAM_UNITS[0]])
        self.assertEqual(restored, before)
        self.assertEqual((machine.root / "etc/wsl.conf").read_bytes(), wsl)
        self.assertFalse((machine.root / "etc/cybertron/allow-wsl-gpu").exists())
        self.assertIn("systemctl daemon-reload", machine.log)


class RepositoryTests(unittest.TestCase):
    """No GPU is ever passed into the machine of the programs."""

    PASSES = re.compile(r"--gpus\b|nvidia\.com/gpu|--device[= ]/dev/|driver:\s*nvidia|capabilities:\s*\[\s*\"?gpu"
                        r"|^\s*(?:DeviceAllow|BindPaths|BindReadOnlyPaths)=.*(?:/dev/(?:dxg|dri|kfd|nvidia)|/usr/lib/wsl|char-drm|char-nvidia)", re.M)

    def test_nothing_hands_a_gpu_on(self):
        looked = 0
        for folder in ("vm", "mac", "windows", "scripts"):
            for path in (REPO / folder).rglob("*") if (REPO / folder).is_dir() else ():
                if not path.is_file() or "__pycache__" in path.parts:
                    continue
                try:
                    text = path.read_text("utf-8")
                except UnicodeDecodeError:
                    continue
                looked += 1
                self.assertIsNone(self.PASSES.search(text), path)
        self.assertGreater(looked, 20)
        for bad in ("docker run --gpus all x", "podman run --device /dev/dri x", "DeviceAllow=/dev/dxg rw", "BindPaths=/dev/dri"):
            self.assertRegex(bad, self.PASSES)

    def test_no_container_files(self):
        """When one comes, it has to follow the rule in SPEC.md, and this test has to look into it."""
        names = [path.name for folder in ("vm", "mac", "windows", "scripts") for path in (REPO / folder).rglob("*")]
        self.assertEqual([name for name in names if re.match(r"(Dockerfile|Containerfile|(docker-)?compose\.ya?ml)", name)], [])


if __name__ == "__main__":
    unittest.main()
