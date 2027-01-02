"""Use GPU in the macOS launcher (mac/cybertron): the helper, the install, the upgrade of its files, the commands.

Nothing here touches a VM, the internet or a GPU. The VM is a stub `limactl` whose gridctl is a small script with
its state in a folder; downloads are made-up files behind file://, hashed when the test runs; signing keys are
made for the test and deleted with it. The private Python is a stand-in, except in TestRealInstall, where the
venv and the offline pip are real, and in TestWhole, where the real service runs with a backend that trains nothing.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import shutil
import signal
import struct
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import time
import unittest
import zipfile
import zlib
from pathlib import Path

from cybertron_common import hostgpu
from release_support import Key, needs_ssh_keygen

REPO = Path(__file__).resolve().parent.parent
CLI = REPO / "mac" / "cybertron"
IS_MAC = sys.platform == "darwin"
NAMESPACE = "cybertron-host-bundle"
RID = "0123456789abcdef"

STUB_LIMACTL = """\
    #!/bin/bash
    # A VM in a folder: $VM/state, $VM/next (a request), $VM/sudo (names), $VM/<document>.json.
    case "$1" in
        --version) echo "limactl version 2.3.0"; exit 0 ;;
        list)
            case "$*" in
                *Status*) cat "$VM/state" ;;
                *CPUs*) echo "4 6442450944 21474836480" ;;
                *PortForwards*) echo 7717 ;;
            esac
            exit 0 ;;
        stop) echo Stopped > "$VM/state"; echo "lima $*" >> "$VM/calls"; exit 0 ;;
        shell) ;;
        *) echo "lima $*" >> "$VM/calls"; exit 0 ;;
    esac
    shift 4                                   # shell --workdir / cybertron
    [ "$1 $2" = "sudo /opt/cybertron/vm/gridctl" ] || { echo "guest $*" >> "$VM/calls"; exit 0; }
    shift 2
    [ -e "$VM/old" ] && exit 2
    [ "$1 ${2:-}" = "gpu-request wait" ] || echo "$*" >> "$VM/calls"
    case "$1 ${2:-}" in
        "gpu-request wait")
            [ -e "$VM/next" ] || sleep 0.2
            [ ! -e "$VM/slow" ] || sleep 20
            if [ -e "$VM/raw" ]; then cat "$VM/raw"; rm "$VM/raw"
            elif [ -e "$VM/next" ]; then printf '{"request": "%s"}\\n' "$(cat "$VM/next")"; rm "$VM/next"
            else echo '{"request": ""}'; fi ;;
        "gpu-host-state "*)
            cat > "$VM/$2.new"
            [ "$2" = progress ] && { cat "$VM/$2.new"; echo; } >> "$VM/progress.log"
            mv "$VM/$2.new" "$VM/$2.json"; echo '{"ok": true}' ;;
        "gpu-link status")
            printf '{"on": %s, "sudo_programs": [%s]}\\n' "$([ -e "$VM/on" ] && echo true || echo false)" "$(cat "$VM/sudo")" ;;
        "gpu-link on")
            key="$(cat)"
            rm -f "$VM/was-on"
            if [ -n "${LINK_CLIENT:-}" ]; then
                printf '%s' "$key" > "$VM/key"
                "$STUB_PYTHON" "$LINK_CLIENT" "$VM" >/dev/null 2>&1 </dev/null &
            fi
            touch "$VM/on"; echo '{"ok": true, "on": true}' ;;
        "gpu-link off") rm -f "$VM/on"; echo '{"ok": true, "on": false}' ;;
        "gpu-host-bundle "*) cat "$VM/bundle.tar" ;;
        "feature-lock "*)
            case "${3:-}" in on) touch "$VM/locked-inside" ;; off) rm -f "$VM/locked-inside" ;; esac
            printf '{"ok": true, "locks": {"gpu": %s}}\\n' "$([ -e "$VM/locked-inside" ] && echo true || echo false)" ;;
        *) echo '{"ok": true}' ;;
    esac
"""

# The private Python as the launcher uses it. Every start is noted with its arguments.
STUB_PRIVATE = """\
    #!/bin/bash
    echo "$*" >> "@ROOT@/python.log"
    case "$*" in
        *"-m venv"*) mkdir -p "@GPU@/venv/bin"; cp "$0" "@GPU@/venv/bin/python3" ;;
        *sysconfig*) mkdir -p "@GPU@/venv/lib/site"; echo "@GPU@/venv/lib/site" ;;
        *add-model*) mkdir -p "@GPU@/workspace/models"; while [ "$1" != --name ]; do shift; done
            [ -e "@ROOT@/bad-model" ] && exit 1
            echo '{}' > "@GPU@/workspace/models/_$2.json" ;;
        *" status") exit 4 ;;
    esac
    exit 0
"""


def write_exe(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text))
    path.chmod(0o755)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tar_of(entries: list, mode: str = "w") -> bytes:
    """A tar of (name or TarInfo, bytes)."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode=mode, format=tarfile.USTAR_FORMAT) as archive:
        for member, data in entries:
            if isinstance(member, str):
                member = tarfile.TarInfo(member)
                member.mode = 0o755 if member.name.endswith("python3") else 0o644
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return out.getvalue()


def wheel() -> bytes:
    """A package that is nothing but a number."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("made_up.py", "NUMBER = 41\n")
        archive.writestr("made_up-1.0.dist-info/METADATA", "Metadata-Version: 2.1\nName: made-up\nVersion: 1.0\n")
        archive.writestr("made_up-1.0.dist-info/WHEEL",
                         "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        archive.writestr("made_up-1.0.dist-info/RECORD",
                         "made_up.py,,\nmade_up-1.0.dist-info/METADATA,,\nmade_up-1.0.dist-info/WHEEL,,\n"
                         "made_up-1.0.dist-info/RECORD,,\n")
    return out.getvalue()


@unittest.skipUnless(IS_MAC, "the macOS launcher")
class MacRig(unittest.TestCase):
    """An installed launcher in a folder directly below /tmp: a socket path may have 104 bytes."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ckm-", dir="/tmp")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home, self.vm, self.bin, self.web = (self.tmp / name for name in ("ct", "vm", "stubs", "web"))
        for folder in (self.vm, self.bin, self.web, self.home / "bin", self.home / "share", self.home / "logs",
                       self.home / "lima" / "cybertron"):
            folder.mkdir(parents=True)
        self.gpu = self.home / "gpu"
        self.cli = self.home / "bin" / "cybertron"
        shutil.copy(CLI, self.cli)
        for name in ("gpu-install.json", "gpu-models.json"):
            shutil.copy(REPO / "mac" / name, self.home / "share" / name)
        for part, source in (("cybertron_hostgpu", "hostgpu"), ("cybertron_common", "common")):
            shutil.copytree(REPO / source / part, self.home / "share" / "hostgpu" / part,
                            ignore=shutil.ignore_patterns("__pycache__"))
        instance = self.home / "lima" / "cybertron"
        (instance / "lima.yaml").write_text("# stub\n")
        (instance / "ssh.config").write_text('Host lima-cybertron\n  User "grid"\n')
        (self.home / ".cybertron-home").write_text("x\n")
        (self.home / "config").write_text("PORT=1\nLIMACTL=%s\nVERSION=0.3.0\nINSTALLED_AT=x\n" % (self.bin / "limactl"))
        (self.vm / "state").write_text("Running\n")
        (self.vm / "sudo").write_text("")
        write_exe(self.bin / "limactl", STUB_LIMACTL)
        write_exe(self.bin / "ssh", '#!/bin/bash\necho "ssh $*" >> "$VM/calls"\n[ ! -e "$VM/no-ssh" ]\n')
        write_exe(self.bin / "uname", "#!/bin/bash\necho arm64\n")
        write_exe(self.bin / "ioreg", '#!/bin/bash\necho \'  "gpu-core-count" = 19\'\n')
        write_exe(self.bin / "sysctl", '#!/bin/bash\ncase "$2" in hw.ncpu) echo 10 ;; hw.memsize) cat "$VM/ram" ;;'
                                       ' *) echo "Apple M2 Pro" ;; esac\n')
        write_exe(self.bin / "osascript", '#!/bin/bash\nprintf "%s|" "$@" >> "$VM/notified"; echo >> "$VM/notified"\n'
                                          '[ ! -e "$VM/no-notify" ]\n')
        (self.vm / "ram").write_text("34359738368\n")

    # -- running -------------------------------------------------------------------------------

    def env(self, **extra) -> dict:
        return {"HOME": str(self.tmp), "USER": "somebody", "PATH": "%s:/usr/bin:/bin:/usr/sbin:/sbin" % self.bin,
                "CYBERTRON_HOME": str(self.home), "CYBERTRON_SECURITY": "/usr/bin/false", "VM": str(self.vm), "CYBERTRON_NO_OPEN": "1", "TMPDIR": str(self.tmp),
                "CYBERTRON_LIMA_FALLBACKS": "", "CYBERTRON_NO_HELPER": "1", "CYBERTRON_GPU_PROTO": "=file",
                "STUB_PYTHON": sys.executable, **extra}

    def run_cli(self, *args, **extra):
        return subprocess.run(["/bin/bash", str(self.cli), *args], env=self.env(**extra), capture_output=True,
                              text=True, stdin=subprocess.DEVNULL, timeout=90)

    def source(self, script: str, **extra):
        """A piece of the launcher, after what a command does first."""
        return subprocess.run(["/bin/bash", "-c", 'source "$1"; find_usable_lima; gpu_dirs; ' + script, "test", str(self.cli)],
                              env=self.env(**extra), capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=90)

    def helper(self, before: str = "", **extra) -> subprocess.Popen:
        """The helper in the foreground. ``before`` runs after the launcher was read."""
        command = ["/bin/bash", str(self.cli), "gpu-helper"]
        if before:
            command = ["/bin/bash", "-c", 'source "$1"; %s; cmd_gpu_helper' % before, "test", str(self.cli), "gpu-helper"]
        log = open(self.tmp / "helper.log", "ab")
        self.addCleanup(log.close)
        process = subprocess.Popen(command, env=self.env(**extra), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                   start_new_session=True)
        self.addCleanup(self.end, process)
        return process

    @staticmethod
    def end(process: subprocess.Popen) -> None:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def until(self, test, seconds: float = 25, what: str = ""):
        end = time.monotonic() + seconds
        while True:
            found = test()
            if found:
                return found
            if time.monotonic() > end:
                log = self.tmp / "helper.log"
                self.fail("%s did not happen\nprogress %s\nnotes %s\nlog %s" % (
                    what or "it", self.progress()[-5:], self.notes()[-5:], log.read_text()[-2000:] if log.exists() else ""))
            time.sleep(0.05)

    # -- what there is -----------------------------------------------------------------------------

    def said(self, name: str) -> dict:
        path = self.vm / (name + ".json")
        return json.loads(path.read_text()) if path.exists() else {}

    def progress(self) -> list[dict]:
        path = self.vm / "progress.log"
        return [hostgpu.check_progress(line.encode()) for line in path.read_text().splitlines()] if path.exists() else []

    def last(self) -> tuple[str, str]:
        found = self.progress()
        return (found[-1]["phase"], found[-1]["failure"]) if found else ("", "")

    def calls(self) -> list[str]:
        path = self.vm / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def notes(self) -> list[str]:
        path = self.gpu / "audit-waiting.jsonl"
        return [json.loads(line)["event"] for line in path.read_text().splitlines()] if path.exists() else []

    def python_log(self) -> str:
        path = self.tmp / "python.log"
        return path.read_text() if path.exists() else ""

    def request(self, verb: str, arg: str = "", nonce: str = "", rid: str = RID) -> None:
        """What a click leaves, with the nonce the helper told last."""
        if verb != "off":
            nonce = nonce or self.until(lambda: self.said("beside").get("nonce"), what="the nonce")
        text = " ".join(word for word in (verb, rid, nonce, arg) if word)
        (self.vm / "next.new").write_text(text)
        os.replace(self.vm / "next.new", self.vm / "next")

    # -- lists of made-up files ----------------------------------------------------------------------

    def put(self, name: str, data: bytes) -> dict:
        (self.web / name).write_bytes(data)
        return {"name": name, "url": "file://%s/%s" % (self.web, name), "size": len(data), "sha256": sha(data)}

    def private_python(self) -> str:
        text = textwrap.dedent(STUB_PRIVATE)
        return text.replace("@ROOT@", str(self.tmp)).replace("@GPU@", str(self.gpu))

    def release(self, python: str = "", files=(), models=()) -> dict:
        """A released list: a runtime, a wheel and a converter, and models."""
        python = python or self.private_python()
        runtime = dict(self.put("runtime.tar.gz", tar_of([("python/bin/python3", python.encode())], "w:gz")), kind="runtime")
        package = dict(self.put("made_up-1.0-py3-none-any.whl", wheel()), kind="wheel", package="made-up", version="1.0")
        folder = dict(self.put("converter.tar.gz", tar_of([("converter/convert.py", b"#\n")], "w:gz")), kind="folder")
        table = {"format": 1, "released": True, "about": "", "install": [
            {"name": "runtime", "title": "A private Python", "version": "3.0", "size_mb": 1, "files": [runtime]},
            {"name": "made-up", "title": "Made up (for a test)", "version": "1.0", "size_mb": 1,
             "files": [package, *files]}],
            "converter": [{"name": "converter", "title": "Converter", "version": "1", "size_mb": 1, "files": [folder]}]}
        self.write_table(table)
        models = models or [{"name": "tiny-4bit", "title": "Tiny", "billions": 0.5, "bits": 4, "size_mb": 1,
                             "license": "Apache-2.0", "files": [self.put("config.json", b"{}"),
                                                               self.put("model.safetensors", b"w" * 5000)]}]
        (self.home / "share" / "gpu-models.json").write_text(json.dumps(
            {"format": 1, "released": True, "about": "", "models": models}))
        return table

    def write_table(self, table: dict) -> None:
        (self.home / "share" / "gpu-install.json").write_text(json.dumps(table))

    def install(self, which: str = "install", **extra):
        return self.source('GPU_WHO=terminal; GPU_MARK="$(gpu_off_count)"; gpu_install ' + which, **extra)


class TestShipped(MacRig):
    def check_pins(self, entries, entry):
        """Every shipped pin names a real file: https, a size in bytes and a SHA-256 (see 'The two lists of Use GPU')."""
        self.assertTrue(entries, entry)
        for item in entries:
            self.assertRegex(item["name"], r"^[a-z0-9-]+$")
            self.assertIsInstance(item["size_mb"], int)
            self.assertTrue(item["files"], item["name"])
            for f in item["files"]:
                self.assertTrue(f["url"].startswith("https://"), f["url"])
                self.assertRegex(f["sha256"], r"^[0-9a-f]{64}$")
                self.assertIsInstance(f["size"], int)
                self.assertGreater(f["size"], 0)
                if entry != "models":
                    self.assertIn(f["kind"], ("runtime", "wheel", "folder"))
                    if f["kind"] == "wheel":
                        self.assertTrue(f["package"] and f["version"])
        if entry == "install":
            self.assertEqual([f["kind"] for f in entries[0]["files"]], ["runtime"])

    def test_the_shipped_lists_are_released_and_complete(self):
        """Released means every shipped file is pinned, the GGUF converter among them."""
        for name, lists in (("gpu-install.json", ("install", "converter")), ("gpu-models.json", ("models",))):
            data = json.loads((REPO / "mac" / name).read_text())
            self.assertEqual((data["format"], data["released"]), (1, True))
            for entry in lists:
                self.check_pins(data[entry], entry)
        converter = json.loads((REPO / "mac" / "gpu-install.json").read_text())["converter"]
        self.assertTrue(converter)
        for item in converter:
            folders = [f for f in item["files"] if f["kind"] == "folder"]
            self.assertEqual(len(folders), 1)
            self.assertRegex(folders[0]["url"], r"^https://github\.com/ggml-org/llama\.cpp/archive/[0-9a-f]{40}\.tar\.gz$")
            self.assertTrue(all(f["kind"] in ("folder", "wheel") for f in item["files"]))
            packages = {f["package"] for f in item["files"] if f["kind"] == "wheel"}
            self.assertLessEqual({"torch", "setuptools", "sympy", "networkx", "mpmath"}, packages)
        self.source("gpu_make_offer")
        offer, _ = hostgpu.check_offer((self.gpu / "run" / "offer.json").read_bytes())
        verbs = ["off", "on", "test", "model-add", "model-remove", "remove-install", "clear-halt", "host-update"]
        if converter:
            verbs.append("converter-add")
        self.assertEqual((offer["situation"], offer["released"], offer["verbs"]), ("ready", True, verbs))
        self.assertEqual([m["name"] for m in offer["models"]],
                         [m["name"] for m in json.loads((REPO / "mac" / "gpu-models.json").read_text())["models"]])
        self.assertNotIn("not in this version yet", self.run_cli("gpu").stdout)
        self.assertIn("Use GPU", self.run_cli("status").stdout)

    def test_the_official_llama_cpp_archive_becomes_the_converter(self):
        self.release()
        proc = self.install()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        top = "llama.cpp-" + "a" * 40
        good = [(top + "/convert_hf_to_gguf.py", b"# converter" + bytes([10])), (top + "/conversion/__init__.py", b""),
                (top + "/gguf-py/gguf/__init__.py", b""), (top + "/models/templates/x.jinja", b"x"),
                (top + "/LICENSE", b"MIT"), (top + "/src/llama.cpp", b"not needed")]

        def put(entries):
            table = json.loads((self.home / "share" / "gpu-install.json").read_text())
            table["converter"][0]["files"] = [dict(self.put("llama.tar.gz", tar_of(entries, "w:gz")), kind="folder")]
            self.write_table(table)
            counts = self.gpu / "counts" / "installs"
            if counts.exists():
                counts.unlink()
            return self.install("converter")

        proc = put(good)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        got = self.gpu / "converter"
        self.assertEqual((got / "convert_hf_to_gguf.py").read_bytes(), good[0][1])
        self.assertTrue((got / "models/templates/x.jinja").is_file())
        self.assertFalse((got / "src").exists())
        for bad in (good[1:], [(name.replace(top, "llama.cpp-master"), data) for name, data in good],
                    good + [("other/file", b"x")]):
            self.assertNotEqual(put(bad).returncode, 0)
            self.assertEqual((got / "convert_hf_to_gguf.py").read_bytes(), good[0][1])

    def test_a_list_that_is_not_released_offers_nothing(self):
        for name in ("gpu-install.json", "gpu-models.json"):
            path = self.home / "share" / name
            table = json.loads(path.read_text())
            table["released"] = False
            path.write_text(json.dumps(table))
        self.source("gpu_make_offer")
        offer, _ = hostgpu.check_offer((self.gpu / "run" / "offer.json").read_bytes())
        self.assertEqual((offer["situation"], offer["released"], offer["verbs"]), ("not-yet", False, ["off", "host-update"]))
        for args in (("gpu", "on", "--yes"), ("gpu", "test")):
            proc = self.run_cli(*args)
            self.assertEqual(proc.returncode, 3, proc.stderr)
            self.assertIn("not in this version yet", proc.stderr)
        self.assertIn("not in this version yet", self.run_cli("gpu").stdout)
        self.assertEqual(self.install().returncode, 1)
        self.assertNotIn("Use GPU", self.run_cli("status").stdout)

    def test_an_install_brings_the_whole_gpu_part(self):
        share = self.home / "share"
        shutil.rmtree(share)
        proc = self.source('REPO="%s"; install_cli' % REPO)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for name in ("gpu-install.json", "gpu-models.json"):
            self.assertEqual((share / name).read_bytes(), (REPO / "mac" / name).read_bytes())
        self.assertEqual((share / "release-signers").read_bytes(), (REPO / "vm" / "release-signers").read_bytes())
        source = REPO / "hostgpu" / "cybertron_hostgpu"
        wanted = {str(path.relative_to(source)) for pattern in ("*.py", "backends/*.py", "*.sb.in") for path in source.glob(pattern)}
        code = share / "hostgpu"
        self.assertEqual({str(path.relative_to(code / "cybertron_hostgpu")) for path in (code / "cybertron_hostgpu").rglob("*")
                          if path.is_file()}, wanted)
        self.assertEqual({path.name for path in (code / "cybertron_common").iterdir()}, {"__init__.py", "hostgpu.py"})
        # and every one of these files is allowed in an upgrade from the page
        for name in sorted(wanted):
            self.assertEqual(self.source('gpu_bundle_name "hostgpu/cybertron_hostgpu/%s"' % name).returncode, 0, name)

    def test_every_failure_the_launcher_names_is_known(self):
        import re
        text = CLI.read_text()
        for word in set(re.findall(r"gpu_fail ([a-z]+)", text)):
            self.assertIn(word, hostgpu.FAILURES)
        for word in set(re.findall(r"gpu_progress ([a-z]+)", text)):
            self.assertIn(word, hostgpu.PHASES)

    def test_notifications_are_fixed_texts_handed_over_as_arguments(self):
        for key in ("on", "install", "model", "removed", "update"):
            self.assertEqual(self.source("gpu_notify " + key).returncode, 0)
        lines = (self.vm / "notified").read_text().splitlines()
        self.assertEqual(len(lines), 5)
        for line in lines:
            script, text = line.rsplit("|", 3)[0], line.rsplit("|", 3)[1]
            self.assertEqual(script, "-e|on run argv|-e|display notification (item 1 of argv) with title (item 2 of argv)|"
                                     "-e|end run")
            self.assertTrue(text.endswith("."), line)
        self.assertEqual(self.source('gpu_notify "x\\" & evil"').returncode, 1)
        (self.vm / "no-notify").touch()
        self.assertEqual(self.source("gpu_notify on").returncode, 0)
        self.assertIn("notify.failed", self.notes())


class TestOffer(MacRig):
    def offer(self) -> dict:
        self.assertEqual(self.source("gpu_make_offer").returncode, 0)
        return hostgpu.check_offer((self.gpu / "run" / "offer.json").read_bytes())[0]

    def test_ready(self):
        self.release()
        offer = self.offer()
        self.assertEqual((offer["situation"], offer["backend"], offer["host_version"]), ("ready", "mac-mlx", "0.3.0"))
        self.assertEqual(offer["device"], {"name": "Apple M2 Pro", "memory_gb": 32, "gpu_cores": 19})
        self.assertEqual([item["title"] for item in offer["install"]], ["A private Python", "Made up (for a test)"])
        self.assertEqual((offer["models"][0]["name"], offer["models"][0]["billions"], offer["models"][0]["installed"]),
                         ("tiny-4bit", 0.5, False))
        self.assertIn("converter-add", offer["verbs"])
        self.assertEqual(set(offer["verbs"]), set(hostgpu.REQUESTS))

    def test_reasons_against_it(self):
        self.release()
        (self.vm / "ram").write_text("8589934592\n")
        self.assertEqual(self.offer()["situation"], "too-little-memory")
        (self.vm / "ram").write_text("34359738368\n")
        write_exe(self.bin / "uname", "#!/bin/bash\necho x86_64\n")
        self.assertEqual(self.offer()["situation"], "no-gpu")
        (self.gpu / "HALT").touch()
        self.assertEqual(self.offer()["situation"], "halted")
        (self.gpu / "LOCK").touch()
        offer = self.offer()
        self.assertEqual((offer["situation"], offer["verbs"]), ("locked", ["off"]))

    def test_strange_texts_of_the_table_still_make_a_valid_offer(self):
        table = self.release()
        table["install"][0]["title"] = 'A "quoted" <b>title</b> \\ with\nlines'
        self.write_table(table)
        self.assertEqual(self.offer()["install"][0]["title"], "A quoted btitleb  withlines")


class TestHelper(MacRig):
    """Requests as the page leaves them. What a good one starts is replaced by a note."""

    WORK = 'gpu_work() { echo "$GPU_WHO $GPU_REQUEST $*" >> "$VM/work"; }'

    def work(self) -> list[str]:
        path = self.vm / "work"
        return path.read_text().splitlines() if path.exists() else []

    def ready(self, **extra):
        self.release()
        process = self.helper(self.WORK, **extra)
        self.until(lambda: self.said("beside").get("nonce"), what="the first round")
        return process

    def digest(self) -> str:
        return sha((self.vm / "offer.json").read_bytes())

    def test_a_good_request_works_once(self):
        self.ready()
        beside = self.said("beside")
        self.assertEqual((beside["helper"], beside["memory_in_use_gb"]), (True, 6))
        nonce = beside["nonce"]
        self.assertRegex(nonce, r"^[0-9a-f]{32}$")
        self.request("on", self.digest())
        self.until(self.work, what="the work")
        self.assertEqual(self.work(), ["page %s on %s" % (RID, self.digest())])
        self.until(lambda: self.said("beside")["nonce"] != nonce, what="a new nonce")
        self.request("on", self.digest(), nonce=nonce)
        self.until(lambda: self.last() == ("failed", "changed"), what="the refusal")
        self.assertIn("request.old", self.notes())
        self.assertEqual(len(self.work()), 1)

    def after_worker(self, change: str = "") -> subprocess.CompletedProcess:
        self.release()
        body = r"""
GPU_TOLD=""; GPU_AWAY=""; GPU_ABSENT=0; GPU_FAILS=0
GPU_MARK_FILE="$(gpu_launcher_mark)"
gpu_new_nonce
gpu_work() {
    echo "$1 $2" >> "$VM/work"
    if [ "$1" = model-add ]; then
        mkdir -p "$GPU_MODELS"
        echo '{}' > "$GPU_MODELS/_$2.json"
__CHANGE__
    fi
}
send() {
    local n="$(cat "$GPU_RUN/nonce")" words
    [ -z @ARG3@ ] || n=@ARG3@
    words="$1 __RID__ $n"
    [ -z "$2" ] || words="$words $2"
    printf '%s' "$words" > "$VM/next"
}
gpu_round
first="$(cat "$GPU_RUN/nonce")"
before="$(gpu_sha "$GPU_RUN/offer.json")"
send model-add tiny-4bit
gpu_round
wait "$GPU_WORKER" || true
# The owner sends the next request before the helper has published the new offer.
send converter-add "$before"
gpu_round
echo "before=$before"
echo "after=$(gpu_sha "$GPU_RUN/offer.json")"
echo "work=$(tr '\n' '|' < "$VM/work")"
[ -z "$GPU_WORKER" ] || wait "$GPU_WORKER" || true
send test "" "$first"
gpu_round
echo "replay=$(cat "$VM/progress.json" 2>/dev/null)"
echo "count=$(wc -l < "$VM/work" | tr -d ' ')"
"""
        body = body.replace("@ARG3@", '"' + chr(36) + '{3:-}"')
        proc = self.source(body.replace("__CHANGE__", change).replace("__RID__", RID))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("unbound variable", proc.stderr)
        return proc

    def test_the_next_request_right_after_a_worker_is_taken(self):
        proc = self.after_worker()
        out = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
        self.assertNotEqual(out["before"], out["after"])       # the model is installed now
        self.assertEqual(self.said("offer")["models"][0]["installed"], True)
        self.assertEqual(out["work"], "model-add tiny-4bit|converter-add %s|" % out["before"])
        replay = json.loads(out["replay"])
        self.assertEqual((replay["phase"], replay["failure"]), ("failed", "changed"))
        self.assertEqual(out["count"], "2")
        self.assertIn("request.old", self.notes())

    def test_a_changed_list_still_refuses_the_next_request(self):
        code = (
            "import json,sys; p=sys.argv[1]; d=json.load(open(p)); "
            "d['converter'][0]['version']='9.9'; json.dump(d,open(p,'w'))")
        proc = self.after_worker('        "$STUB_PYTHON" -c "%s" "$HOME/ct/share/gpu-install.json"' % code)
        out = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
        self.assertEqual(out["work"], "model-add tiny-4bit|")
        self.assertTrue(any(p["phase"] == "failed" and p["failure"] == "changed" for p in self.progress()))

    def test_changed_files_behind_the_same_list_refuse_an_earlier_offer(self):
        code = (
            "import json,sys; p=sys.argv[1]; d=json.load(open(p)); "
            "d['converter'][0]['files'][0]['sha256']='0'*64; json.dump(d,open(p,'w'))")
        proc = self.after_worker('        "$STUB_PYTHON" -c "%s" "$HOME/ct/share/gpu-install.json"' % code)
        out = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
        self.assertEqual(out["work"], "model-add tiny-4bit|")
        self.assertTrue(any(p["phase"] == "failed" and p["failure"] == "changed" for p in self.progress()))

    def test_a_finished_worker_does_not_make_the_next_request_busy(self):
        self.release()
        body = r"""
gpu_new_nonce
gpu_work() { echo "$1" >> "$VM/work"; }
gpu_make_offer
( exit 0 ) &
GPU_WORKER=$!
wait "$GPU_WORKER" || true
gpu_take "test __RID__ $(cat "$GPU_RUN/nonce")"
[ -z "$GPU_WORKER" ] || wait "$GPU_WORKER" || true
"""
        proc = self.source(body.replace("__RID__", RID))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.work(), ["test"])

    def test_every_verb_has_its_form(self):
        self.ready()
        good = {"test": "", "remove-install": "", "clear-halt": "", "model-add": "tiny-4bit", "model-remove": "tiny-4bit",
                "converter-add": self.digest(), "host-update": "ab" * 32}
        self.assertEqual({*good, "on", "off"}, set(hostgpu.REQUESTS))
        for number, (verb, arg) in enumerate(good.items(), 1):
            nonce = self.said("beside")["nonce"]
            hostgpu.parse_request(hostgpu.make_request(*(w for w in (verb, RID, nonce, arg) if w)))
            self.request(verb, arg)
            self.until(lambda: len(self.work()) == number, what=verb)
            self.until(lambda: self.said("beside")["nonce"] != nonce, what="a new nonce")
        self.assertEqual([line.split()[2] for line in self.work()], list(good))

    def test_what_does_not_fit_its_form_is_dropped(self):
        self.ready()
        nonce, digest = "a" * 32, "b" * 64
        bad = ["on %s %s" % (RID, nonce), "on %s %s %s more" % (RID, nonce, digest), "ON %s %s %s" % (RID, nonce, digest),
               "install %s %s" % (RID, nonce), "test  %s %s" % (RID, nonce), "test %s %s " % (RID, nonce),
               "test %s %s" % (RID.upper(), nonce), "off %s %s" % (RID, nonce), "model-add %s %s ../x" % (RID, nonce),
               "model-add %s %s -rf" % (RID, nonce), "test $(touch@%s/evil)" % self.vm, "x" * 300]
        for number, line in enumerate(bad, 1):
            (self.vm / "next.new").write_text(line)
            os.replace(self.vm / "next.new", self.vm / "next")
            self.until(lambda: self.notes().count("vm.dropped") == number, what="dropping %r" % line)
        self.assertEqual(self.work(), [])
        self.assertFalse((self.vm / "evil").exists())

    def test_hostile_answers(self):
        self.ready()
        for number, raw in enumerate((b'{"request": "off %s\\n"}' % RID.encode(), b'{"request": "off \xe2\x80\xae"}',
                                      b"\x1b]0;title\x07", b"A" * 300000), 1):
            (self.vm / "raw.new").write_bytes(raw)
            os.replace(self.vm / "raw.new", self.vm / "raw")
            self.until(lambda: self.notes().count("vm.dropped") == number, what=repr(raw[:20]))
        self.assertNotIn("request", self.notes())
        self.assertNotIn("title", (self.gpu / "audit-waiting.jsonl").read_text().replace("with title", ""))

    def test_the_list_changed_since_the_click(self):
        self.ready()
        self.request("on", "0" * 64)
        self.until(lambda: self.last() == ("failed", "changed"), what="the refusal")
        self.assertEqual(self.progress()[-1]["request"], RID)
        self.assertEqual(self.work(), [])

    def test_off_needs_no_nonce(self):
        self.ready()
        before = (self.gpu / "off-mark").read_text() if (self.gpu / "off-mark").exists() else "0"
        self.request("off")
        self.until(lambda: self.last()[0] == "stopped", what="off")
        self.assertNotEqual((self.gpu / "off-mark").read_text(), before)

    def test_locked(self):
        (self.gpu / "run").mkdir(parents=True)
        (self.gpu / "LOCK").touch()
        self.ready()
        self.assertIn("feature-lock gpu on", self.calls())
        self.assertEqual(self.said("offer")["situation"], "locked")
        self.request("test", nonce=self.said("beside")["nonce"])
        time.sleep(1.5)
        self.assertTrue((self.vm / "next").exists(), "a locked Mac does not even ask")
        self.assertEqual(self.work(), [])

    def test_a_lock_that_was_set_inside_stays(self):
        (self.vm / "locked-inside").touch()
        self.ready()
        self.assertEqual(self.run_cli("gpu", "lock").returncode, 0)
        self.assertEqual(self.run_cli("gpu", "unlock").returncode, 0)
        self.until(lambda: self.said("offer")["situation"] == "ready", what="the open offer")
        self.assertTrue((self.vm / "locked-inside").exists())
        self.assertNotIn("feature-lock gpu off", self.calls())

    def test_its_own_lock_goes_with_the_next_offer(self):
        """Unlocked while the grid was stopped."""
        self.run_cli("gpu", "lock")
        self.assertEqual(self.last(), ("stopped", "locked"))
        self.assertTrue((self.vm / "locked-inside").exists())
        (self.gpu / "LOCK").unlink()
        self.ready()
        self.assertFalse((self.vm / "locked-inside").exists())

    def test_locked_also_for_the_files_of_an_upgrade(self):
        """They would be signed. But with the lock nothing the grid asks reaches this Mac while Use GPU is off."""
        (self.gpu / "run").mkdir(parents=True)
        (self.gpu / "LOCK").touch()
        self.ready()
        self.assertEqual(self.said("offer")["verbs"], ["off"])
        self.request("host-update", "ab" * 32)
        time.sleep(1.5)
        self.assertTrue((self.vm / "next").exists())
        self.assertEqual(self.work(), [])

    def test_halted(self):
        (self.gpu / "run").mkdir(parents=True)
        (self.gpu / "HALT").touch()
        self.ready()
        nonce = self.said("beside")["nonce"]
        self.request("on", self.digest())
        self.until(lambda: self.last() == ("failed", "halted"), what="the refusal")
        self.until(lambda: self.said("beside")["nonce"] != nonce, what="a new nonce")
        self.request("clear-halt")
        self.until(self.work, what="clear-halt")

    def test_too_many_requests(self):
        (self.gpu / "counts").mkdir(parents=True)
        (self.gpu / "counts" / "requests").write_text("%d\n" % time.time() * 30)
        self.ready()
        self.request("test")
        self.until(lambda: self.last() == ("failed", "limit"), what="the limit")
        self.assertEqual(self.work(), [])

    def test_exactly_one_and_its_end(self):
        first = self.ready()
        second = self.helper(self.WORK)
        self.assertEqual(second.wait(20), 0)
        self.assertIsNone(first.poll())
        self.assertIn('"helper": true', self.run_cli("gpu", "status", "--json").stdout)
        first.terminate()
        first.wait(20)
        mark = self.gpu / "run" / "helper.pid"
        self.assertFalse(mark.exists(), (first.pid, first.returncode, mark.exists() and mark.read_text(), sorted(p.name for p in mark.parent.iterdir())))

    def test_its_end_leaves_no_timer(self):
        (self.vm / "slow").touch()
        process = self.ready()

        def groups() -> set:
            """The process groups of the helper: its own, and while it asks those of the call and of the timer."""
            lines = subprocess.run(["/bin/ps", "-axww", "-o", "pgid=,command="], capture_output=True, text=True).stdout.splitlines()
            return {line.split()[0] for line in lines if str(self.cli) in line}

        before = self.until(lambda: len(groups()) >= 3 and groups(), what="the call")
        process.terminate()
        process.wait(20)

        def left() -> list:
            lines = subprocess.run(["/bin/ps", "-axo", "pgid=,stat=,command="], capture_output=True, text=True).stdout.splitlines()
            return [line for line in lines if line.split()[0] in before and not line.split()[1].startswith("Z")]

        self.until(lambda: not left(), 5, "the end of the timer")

    def test_a_pid_of_something_else_does_not_count(self):
        (self.gpu / "run").mkdir(parents=True)
        other = subprocess.Popen(["/bin/sleep", "60"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        (self.gpu / "run" / "helper.pid").write_text("%d\n" % other.pid)
        self.ready()
        self.assertNotEqual((self.gpu / "run" / "helper.pid").read_text().strip(), str(other.pid))

    def test_it_ends_with_the_grid(self):
        process = self.ready()
        (self.vm / "state").write_text("Stopped\n")
        self.assertEqual(process.wait(30), 0)

    def test_a_grid_without_these_words(self):
        """An upgraded launcher beside an older grid: it waits quietly, and says nothing wrong."""
        (self.vm / "old").touch()
        self.release()
        process = self.helper(self.WORK + "; gpu_nap() { sleep 0.1; }")
        time.sleep(2)
        self.assertIsNone(process.poll())
        (self.vm / "old").unlink()
        self.until(lambda: self.said("beside").get("nonce"), what="the first round")

    def test_start_runs_the_helper_and_stop_ends_it(self):
        # gpu_helper_start gives the helper a clean environment: the stubs need their folder written in
        for stub in ("limactl", "ssh", "osascript"):
            path = self.bin / stub
            path.write_text(path.read_text().replace("#!/bin/bash\n", "#!/bin/bash\nVM=%s\n" % self.vm, 1))
        self.source("gpu_helper_start", CYBERTRON_NO_HELPER="0")
        self.addCleanup(self.source, "gpu_helper_stop")
        self.until(lambda: self.said("beside").get("nonce"), what="the first round")
        pid = (self.gpu / "run" / "helper.pid").read_text()
        self.source("gpu_helper_start", CYBERTRON_NO_HELPER="0")
        self.assertEqual((self.gpu / "run" / "helper.pid").read_text(), pid)
        self.source("gpu_helper_stop")
        self.assertFalse((self.gpu / "run" / "helper.pid").exists())
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pid), 0)


class TestInstall(MacRig):
    def test_only_below_its_folder_and_offline(self):
        self.release()
        before = {path for path in self.home.rglob("*") if self.gpu not in path.parents}
        proc = self.install()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual({path for path in self.home.rglob("*") if self.gpu not in path.parents} - before - {self.gpu,
                         self.home / "logs" / "gpu-install.log"}, set())
        self.assertTrue((self.gpu / "installed-install").exists())
        log = self.python_log()
        for word in ("--no-index", "--no-deps", "--require-hashes", "--only-binary :all:", "--isolated"):
            self.assertIn(word, log)
        self.assertTrue(all(line.startswith("-I ") for line in log.splitlines()), log)
        self.assertEqual([p.name for p in self.gpu.glob(".*")], [])
        self.assertEqual(self.source("gpu_has install").returncode, 0)
        phases = [entry["phase"] for entry in self.progress()]
        self.assertEqual((phases[0], phases[-1]), ("downloading", "installing"))

    def test_a_changed_list_counts_as_not_installed(self):
        table = self.release()
        self.install()
        table["install"][1]["files"][0]["sha256"] = "0" * 64
        self.write_table(table)
        self.assertEqual(self.source("gpu_has install").returncode, 1)

    def test_a_wrong_file_is_never_used(self):
        self.release()
        good = (self.web / "runtime.tar.gz").read_bytes()
        for data in (good[:-1] + b"x", good + b"x", good[:-1]):
            shutil.rmtree(self.gpu, True)
            (self.web / "runtime.tar.gz").write_bytes(data)
            self.assertEqual(self.install().returncode, 1)
            self.assertEqual(self.last(), ("failed", "mismatch"))
            self.assertFalse((self.gpu / "python").exists())
            self.assertEqual(self.python_log(), "")
            self.assertEqual(list((self.gpu / "downloads").iterdir()), [])

    def test_offline(self):
        self.release()
        (self.web / "runtime.tar.gz").unlink()
        self.assertEqual(self.install().returncode, 1)
        self.assertEqual(self.last(), ("failed", "offline"))

    def test_only_https(self):
        self.release()
        self.assertEqual(self.install(CYBERTRON_GPU_PROTO="").returncode, 1)
        self.assertEqual(self.last(), ("failed", "offline"))

    def test_an_archive_with_something_else_in_it(self):
        table = self.release()
        bad = self.put("runtime.tar.gz", tar_of([("python/bin/python3", b"x"), ("more/file", b"x")], "w:gz"))
        table["install"][0]["files"] = [dict(bad, kind="runtime")]
        self.write_table(table)
        self.assertEqual(self.install().returncode, 1)
        self.assertEqual(self.last(), ("failed", "install"))
        self.assertFalse((self.gpu / "python").exists())

    def test_a_damaged_list(self):
        for change in ({"name": "../evil"}, {"name": "-x"}, {"size": 0}, {"sha256": "abc"}, {"kind": "script"}):
            table = self.release()
            table["install"][0]["files"][0].update(change)
            self.write_table(table)
            shutil.rmtree(self.gpu, True)
            self.assertEqual(self.install().returncode, 1, change)
            self.assertEqual(self.last(), ("failed", "damaged"), change)
            self.assertFalse((self.gpu / "python").exists())

    def test_three_a_day(self):
        self.release()
        (self.web / "runtime.tar.gz").unlink()
        for _ in range(3):
            self.install()
        self.install()
        self.assertEqual(self.last(), ("failed", "limit"))

    def test_off_ends_a_download(self):
        self.release()
        # a download that never comes to an end
        write_exe(self.bin / "curl", "#!/bin/bash\ntouch \"$VM/loading\"\nsleep 60 & echo $! > \"$VM/sleeper\"; wait\n")
        self.helper()
        self.until(lambda: self.said("beside").get("nonce"), what="the first round")
        self.request("on", sha((self.vm / "offer.json").read_bytes()))
        self.until(lambda: (self.vm / "sleeper").exists(), what="the download")
        self.request("off")
        self.until(lambda: self.last()[0] == "stopped", what="off")
        self.assertFalse((self.gpu / "run" / "busy").exists())
        self.assertFalse((self.gpu / "installed-install").exists())
        self.assertEqual(self.begun(), [])
        sleeper = int((self.vm / "sleeper").read_text())
        self.until(lambda: subprocess.run(["/bin/ps", "-p", str(sleeper)], capture_output=True).returncode, what="its end")

    def begun(self) -> list:
        """Folders of something that did not come to its end."""
        return [path.name for folder in (self.gpu, self.gpu / "downloads") for path in folder.glob(".*")]

    def test_what_was_begun_before_is_removed_by_who_holds_the_lock(self):
        self.release()
        for name in (".model.a", ".unpack.b", "downloads/.wheels.c", "downloads/.new.d"):
            (self.gpu / name / "x").mkdir(parents=True)
        self.source("gpu_sweep")
        self.assertEqual(len(self.begun()), 4, "somebody else may be at it")
        self.source("gpu_work model-remove no-such")
        self.assertEqual(self.begun(), [])

    def test_ctrl_c_ends_the_download(self):
        self.release()
        write_exe(self.bin / "curl", "#!/bin/bash\necho $$ > \"$VM/sleeper.new\"; mv \"$VM/sleeper.new\" \"$VM/sleeper\"\nexec sleep 60\n")
        process = subprocess.Popen(["/bin/bash", str(self.cli), "gpu", "on", "--yes"], env=self.env(), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(self.end, process)
        self.until(lambda: (self.vm / "sleeper").exists(), what="the download")
        process.send_signal(signal.SIGINT)
        self.assertEqual(process.wait(30), 130)
        sleeper = (self.vm / "sleeper").read_text().strip()
        self.until(lambda: subprocess.run(["/bin/ps", "-p", sleeper], capture_output=True).returncode, 5, "the end of curl")
        self.assertEqual(self.begun(), [])
        self.assertFalse((self.gpu / "run" / "busy").exists())
        self.assertEqual(self.last(), ("stopped", ""))

    def test_free_space_is_that_of_its_own_disk(self):
        write_exe(self.bin / "df", '#!/bin/bash\necho head\n[ "$2" = "$HOME" ] && echo "x 0 0 1048576" || echo "x 0 0 104857600"\n')
        self.assertEqual(self.source("free_gb").stdout, "100")
        self.assertEqual(self.source('free_gb "$HOME"').stdout, "1")
        self.assertEqual(self.source('CT_HOME="$CT_HOME/not/there"; free_gb').stdout, "100")

    def test_only_one_takes_over_from_a_holder_that_is_gone(self):
        """Everybody finds the dead one; who is slow must not remove the lock of who was fast."""
        lock = self.gpu / "run" / "busy"
        lock.parent.mkdir(parents=True)
        gone = subprocess.Popen(["/usr/bin/true"])
        gone.wait()
        lock.write_text("%d\n" % gone.pid)
        script = ('source "$1"; rm() { sleep "0.$((RANDOM % 9))"; command rm "$@"; }; touch "$2.$3"; '
                  'while [ ! -e "$VM/go" ]; do sleep 0.02; done; gpu_claim "$2" && echo won; sleep 4')
        several = [subprocess.Popen(["/bin/bash", "-c", script, "test", str(self.cli), str(lock), str(number)], env=self.env(),
                                    stdout=subprocess.PIPE, text=True) for number in range(6)]
        self.until(lambda: len(list(lock.parent.glob("busy.[0-9]"))) == 6, what="all of them")
        (self.vm / "go").touch()
        self.assertEqual("".join(process.communicate(timeout=60)[0] for process in several), "won\n")
        self.assertFalse((self.gpu / "run" / "busy.over").exists())

    def test_models(self):
        self.release()
        self.install()
        proc = self.run_cli("gpu", "models", "add", "tiny-4bit", "--yes")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        folder = self.gpu / "workspace" / "models"
        self.assertEqual({path.name for path in (folder / "tiny-4bit").iterdir()}, {"config.json", "model.safetensors"})
        self.assertIn("(on this Mac)", self.run_cli("gpu", "models").stdout)
        self.assertEqual(self.run_cli("gpu", "models", "remove", "tiny-4bit", "--yes").returncode, 0)
        self.assertEqual(list(folder.iterdir()), [])
        self.assertEqual(self.run_cli("gpu", "models", "add", "../other", "--yes").returncode, 2)
        # looked at once more by the private Python, and not good
        (self.tmp / "bad-model").touch()
        self.assertEqual(self.run_cli("gpu", "models", "add", "tiny-4bit", "--yes").returncode, 1)
        self.assertEqual(self.last(), ("failed", "mismatch"))
        self.assertEqual(list(folder.iterdir()), [])

    def test_remove_keeps_models_and_the_record(self):
        self.release()
        self.install()
        (self.gpu / "workspace" / "models").mkdir(parents=True)
        proc = self.run_cli("gpu", "remove", "--yes")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for name in ("venv", "python", "downloads", "installed-install"):
            self.assertFalse((self.gpu / name).exists(), name)
        self.assertTrue((self.gpu / "workspace" / "models").exists())
        self.assertIn("removed", self.notes())

    def test_one_thing_at_a_time_and_a_holder_that_is_gone(self):
        self.release()
        (self.gpu / "run").mkdir(parents=True)
        holder = subprocess.Popen(["/bin/bash", "-c", "sleep 60; :", "cybertron"])
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        (self.gpu / "run" / "busy").write_text("%d\n" % holder.pid)
        proc = self.run_cli("gpu", "remove", "--yes")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("something else is being done", proc.stderr)
        holder.kill()
        holder.wait()
        self.assertEqual(self.run_cli("gpu", "remove", "--yes").returncode, 0)


class TestComeBack(MacRig):
    """It was on before an upgrade."""

    def setUp(self):
        super().setUp()
        self.table = self.release()
        self.assertEqual(self.install().returncode, 0)
        self.mark = self.gpu / "COMEBACK"
        self.mark.touch()

    def come_back(self, before: str = ""):
        return self.source('GPU_MARK_FILE="$(gpu_launcher_mark)"; GPU_WORKER=""; %s gpu_come_back; '
                           '[ -z "$GPU_WORKER" ] || wait "$GPU_WORKER"' % before)

    def test_nothing_new_is_installed_without_a_yes(self):
        self.table["install"][1]["files"][0].update(version="2.0", sha256="1" * 64)
        self.write_table(self.table)
        before = self.python_log()
        self.come_back()
        self.assertEqual(self.last(), ("failed", "changed"))
        self.assertEqual(self.python_log(), before)             # nothing was installed, and nothing started
        self.assertNotIn("downloading", [entry["phase"] for entry in self.progress()[-3:]])
        self.assertFalse(self.mark.exists())
        self.assertEqual(self.notes().count("install"), 1)
        self.source("gpu_make_offer")                           # so the page shows the list and asks
        self.assertFalse(json.loads((self.gpu / "run" / "offer.json").read_text())["installed"])

    def test_it_tries_again_only_when_the_connection_was_the_reason(self):
        steps = "gpu_service_start() { :; }; gpu_run_test() { :; }; gpu_service_end() { :; }; "
        failed = steps + "gpu_connect() { gpu_fail connection; };"
        for number in ("1", "2", "3"):
            self.come_back(failed)
            self.assertEqual((self.last(), self.mark.read_text().strip()), (("failed", "connection"), number))
        self.come_back(failed)
        self.assertFalse(self.mark.exists())
        self.mark.touch()
        self.come_back(steps + "gpu_run_test() { gpu_fail sandbox; };")
        self.assertEqual((self.last(), self.mark.exists()), (("failed", "sandbox"), False))
        self.mark.touch()
        self.come_back(steps + "gpu_connect() { :; };")
        self.assertEqual((self.last(), self.mark.exists()), (("done", ""), False))

    def test_who_ends_the_wish(self):
        for who, stays in (("page", False), ("terminal", False), ("lock", False), ("stop", False), ("sudo", False),
                           ("ended", True), ("upgrade --keep-jobs", True)):
            self.mark.touch()
            self.source("gpu_turn_off " + who)
            self.assertEqual(self.mark.exists(), stays, who)

    def test_what_the_server_is_told_about_the_end(self):
        told = self.gpu / "ended"
        self.mark.unlink()
        for who, word in (("ended", "failed"), ("upgrade --keep-jobs", "failed"), ("page", ""), ("link", "failed"), ("sudo", "failed"),
                          ("terminal", "owner"), ("link", "owner"), ("page", ""), ("lock", "owner"), ("page", ""), ("stop", "owner"),
                          ("page", ""), ("stop-all", "owner")):
            self.source("gpu_turn_off %s; gpu_new_nonce; gpu_tell_beside" % who)
            self.assertEqual((told.read_text() if told.exists() else "", self.said("beside")["ended"]), (word, word), who)

    def test_turning_on_ends_that_and_a_failure_brings_it_back(self):
        steps = "gpu_service_start() { :; }; gpu_run_test() { :; }; gpu_service_end() { :; }; "
        (self.gpu / "ended").write_text("failed")
        self.come_back(steps + "gpu_connect() { gpu_fail connection; };")
        self.assertEqual((self.gpu / "ended").read_text(), "failed")
        (self.gpu / "ended").write_text("owner")
        # the server knows it before it hears that it is on
        self.come_back(steps + 'gpu_helper_pid() { echo 1; }; gpu_new_nonce; gpu_connect() { cp "$VM/beside.json" "$VM/then.json"; };')
        self.assertEqual(self.said("then")["ended"], "")
        self.assertFalse((self.gpu / "ended").exists())

    def test_jobs_that_were_kept_end_with_an_off_by_somebody(self):
        mark = self.gpu / "run" / "end-jobs"
        for who, there in (("upgrade --keep-jobs", False), ("ended", False), ("link", False), ("page", True)):
            self.source("gpu_turn_off " + who)
            self.assertEqual(mark.exists(), there, who)

    def test_locks(self):
        note = 'gpu_work() { echo "$GPU_WHO $*" >> "$VM/work"; };'
        (self.gpu / "LOCK").touch()         # on was the terminal's word, and so was the upgrade
        self.come_back(note)
        self.assertEqual((self.vm / "work").read_text().split(), ["upgrade", "on"])
        (self.vm / "work").unlink()
        (self.gpu / "HALT").touch()
        self.come_back(note)
        self.assertFalse((self.vm / "work").exists() or self.mark.exists())


class TestRealInstall(MacRig):
    def test_a_real_venv_and_an_offline_pip_that_checks_hashes(self):
        """The runtime is a door to the Python of this test; the venv, pip and the package are real."""
        real = getattr(sys, "_base_executable", sys.executable)
        table = self.release(python='#!/bin/bash\nexec "%s" "$@"\n' % real)
        proc = self.install()
        log = self.home / "logs" / "gpu-install.log"
        self.assertEqual(proc.returncode, 0, proc.stderr + (log.read_text() if log.exists() else ""))
        found = subprocess.run([str(self.gpu / "venv" / "bin" / "python3"), "-I", "-c",
                                "import made_up, cybertron_hostgpu, cybertron_common.hostgpu; print(made_up.NUMBER)"],
                               capture_output=True, text=True, timeout=60)
        self.assertEqual(found.stdout.strip(), "41", found.stderr)
        # the record works with it, and takes in what the launcher noted
        text = self.run_cli("gpu", "log").stdout
        self.assertIn("What Use GPU needs is installed.", text)
        self.assertEqual(self.notes(), [])
        # pip itself refuses a package whose version is not the listed one
        table["install"][1]["files"][0]["version"] = "2.0"
        self.write_table(table)
        self.assertEqual(self.install().returncode, 1)
        self.assertEqual(self.last(), ("failed", "install"))
        self.assertFalse((self.gpu / "installed-install").exists())


@needs_ssh_keygen
class TestHostUpdate(MacRig):
    def setUp(self):
        super().setUp()
        self.keys = self.tmp / "keys"
        self.keys.mkdir()
        self.key = Key(self.keys)
        (self.home / "share" / "release-signers").write_text(self.key.line)

    def files(self, version: str = "0.4.0") -> dict:
        out = {"VERSION": version + "\n", "cybertron": self.cli.read_text() + "# the new one\n"}
        for name in ("gpu-install.json", "gpu-models.json"):
            out[name] = (REPO / "mac" / name).read_text()
        for name in ("hostgpu/cybertron_common/__init__.py", "hostgpu/cybertron_common/hostgpu.py",
                     "hostgpu/cybertron_hostgpu/__init__.py", "hostgpu/cybertron_hostgpu/__main__.py",
                     "hostgpu/cybertron_hostgpu/backends/new.py"):
            out[name] = "# new\n"
        return out

    def bundle(self, entries: dict | None = None, key=None, namespace: str = NAMESPACE, more=(), change=b"") -> str:
        inner = tar_of([(name, text.encode()) for name, text in (entries or self.files()).items()] + list(more))
        signature = (key or self.key).sign(inner, namespace)
        inner += change
        (self.vm / "bundle.tar").write_bytes(tar_of([("host-bundle.tar", inner), ("host-bundle.tar.sig", signature)]))
        return sha(inner)

    def update(self, digest: str):
        return self.source('GPU_WHO=page; gpu_work host-update %s' % digest)

    def snapshot(self) -> dict:
        return {str(path.relative_to(self.home)): path.read_bytes() for path in self.home.rglob("*")
                if path.is_file() and self.gpu not in path.parents}

    def test_a_signed_one_replaces_everything(self):
        proc = self.update(self.bundle())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.last(), ("done", ""))
        self.assertTrue(self.cli.read_text().endswith("# the new one\n"))
        self.assertTrue(os.access(self.cli, os.X_OK))
        code = self.home / "share" / "hostgpu"
        self.assertTrue((code / "cybertron_hostgpu" / "backends" / "new.py").exists())
        self.assertFalse((code / "cybertron_hostgpu" / "service.py").exists(), "the old files are gone")
        self.assertIn("VERSION=0.4.0", (self.home / "config").read_text())
        self.assertEqual([p.name for p in self.home.glob(".host-update*")], [])
        self.assertIn("Cybertron is updating its files on this Mac.", (self.vm / "notified").read_text())

    def test_anything_wrong_changes_nothing(self):
        other = Key(self.keys, "other")
        link = tarfile.TarInfo("hostgpu/cybertron_hostgpu/link.py")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        cases = {
            "another key": dict(key=other), "another purpose": dict(namespace="cybertron-release"),
            "an older version": dict(entries=self.files("0.2.9")), "no version": dict(entries=self.files("x")),
            "a path upwards": dict(more=[("../evil", b"x")]), "an absolute path": dict(more=[("/tmp/evil", b"x")]),
            "a strange name": dict(more=[("config", b"PORT=2\n")]), "a link": dict(more=[(link, b"")]),
            "a name twice": dict(more=[("VERSION", b"9.9.9\n")]), "changed after signing": dict(change=b"\0" * 512),
            "a deeper folder": dict(more=[("hostgpu/cybertron_hostgpu/backends/x/y.py", b"")]),
            "a broken launcher": dict(entries=dict(self.files(), cybertron="if then\n")),
            "a missing file": dict(entries={k: v for k, v in self.files().items() if k != "gpu-models.json"}),
            "a list of another form": dict(entries=dict(self.files(), **{"gpu-install.json": '{"format": 2}'})),
        }
        before = self.snapshot()
        for name, case in cases.items():
            with self.subTest(name):
                self.assertEqual(self.update(self.bundle(**case)).returncode, 1)
                self.assertEqual(self.last(), ("failed", "signature"))
                self.assertEqual(self.snapshot(), before)
        with self.subTest("not the one that was clicked"):
            self.bundle()
            self.assertEqual(self.update("0" * 64).returncode, 1)
        with self.subTest("more files beside the two"):
            digest = self.bundle()
            raw = (self.vm / "bundle.tar").read_bytes()
            with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
                two = [(m.name, archive.extractfile(m).read()) for m in archive.getmembers()]
            (self.vm / "bundle.tar").write_bytes(tar_of(two + [("third", b"")]))
            self.assertEqual(self.update(digest).returncode, 1)
        with self.subTest("garbage"):
            (self.vm / "bundle.tar").write_bytes(os.urandom(2000))
            self.assertEqual(self.update("0" * 64).returncode, 1)
        digest = self.bundle()
        raw = (self.vm / "bundle.tar").read_bytes()
        # a compressed file may have any text where a tar has its mark
        packer = zlib.compressobj(9, zlib.DEFLATED, -15)
        extra = b"\0" * 245 + b"ustar\x0000" + b"\0" * 20
        disguised = (b"\x1f\x8b\x08\x04" + b"\0" * 6 + struct.pack("<H", len(extra)) + extra + packer.compress(raw) +
                     packer.flush() + struct.pack("<II", zlib.crc32(raw), len(raw)))
        self.assertEqual((gzip.decompress(disguised), disguised[257:265]), (raw, b"ustar\x0000"))
        for name, data in (("compressed", gzip.compress(raw)), ("compressed and disguised", disguised)):
            with self.subTest(name):
                (self.vm / "bundle.tar").write_bytes(data)
                self.assertEqual(self.update(digest).returncode, 1)
        with self.subTest("too large"):
            (self.vm / "bundle.tar").write_bytes(raw)
            self.assertEqual(self.source("GPU_BUNDLE_BYTES=%d; GPU_WHO=page; gpu_work host-update %s" % (len(raw) - 1, digest)).returncode, 1)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.tmp / "evil").exists())

    def test_one_that_was_stopped_in_the_middle_is_finished(self):
        stage = self.home / ".host-update"
        for name, text in self.files().items():
            (stage / name).parent.mkdir(parents=True, exist_ok=True)
            (stage / name).write_text(text)
        (self.home / "share" / "hostgpu.new").mkdir()           # what the first try left
        self.assertEqual(self.source("gpu_apply_stage").returncode, 0)
        self.assertTrue(self.cli.read_text().endswith("# the new one\n"))
        self.assertFalse(stage.exists())

    def test_the_helper_goes_on_as_the_new_launcher(self):
        helper = self.helper()
        self.until(lambda: self.said("beside").get("nonce"), what="the first round")
        entries = self.files()
        entries["cybertron"] = self.cli.read_text().replace(
            "cmd_gpu_helper() {\n", 'cmd_gpu_helper() {\n    touch "$VM/new-helper"\n', 1)
        self.request("host-update", self.bundle(entries))
        self.until(lambda: (self.vm / "new-helper").exists(), what="the new helper")
        self.assertIsNone(helper.poll())
        self.until(lambda: self.said("offer").get("host_version") == "0.4.0", what="the new offer")
        self.assertEqual((self.gpu / "run" / "helper.pid").read_text().strip(), str(helper.pid))


class TestCommands(MacRig):
    def test_usage(self):
        for args in (("sideways",), ("on", "now"), ("--bogus",), ("models", "sell", "x"), ("test", "hard")):
            self.assertEqual(self.run_cli("gpu", *args).returncode, 2, args)
        self.assertIn("gpu", self.run_cli("help").stdout)

    def test_lock_and_unlock(self):
        self.assertEqual(self.run_cli("gpu", "lock").returncode, 0)
        self.assertTrue((self.gpu / "LOCK").exists())
        self.assertIn("feature-lock gpu on", self.calls())
        self.assertEqual(self.said("offer")["situation"], "locked")
        self.assertTrue(json.loads(self.run_cli("gpu", "status", "--json").stdout)["locked"])
        self.assertEqual(self.run_cli("gpu", "unlock").returncode, 0)
        self.assertFalse((self.gpu / "LOCK").exists())
        self.assertEqual(self.calls()[-1], "feature-lock gpu off")

    def test_the_lock_of_an_administrator_binds_the_terminal_too(self):
        flag = self.tmp / "lock-gpu"
        flag.touch()
        self.cli.write_text(self.cli.read_text().replace('"/Library/Cybertron/lock-gpu"', '"%s"' % flag))
        self.release()
        for args in (("on", "--yes"), ("unlock",)):
            proc = self.run_cli("gpu", *args)
            self.assertEqual(proc.returncode, 8, proc.stderr)
            self.assertIn("administrator", proc.stderr)

    def test_stop_all_and_clear(self):
        self.release()
        self.assertEqual(self.run_cli("gpu", "stop-all").returncode, 0)
        self.assertTrue((self.gpu / "HALT").exists())
        self.assertEqual(self.last(), ("stopped", "halted"))
        self.assertEqual(self.run_cli("gpu", "on", "--yes").returncode, 8)
        self.assertEqual(self.run_cli("gpu", "clear", "--yes").returncode, 0)
        self.assertFalse((self.gpu / "HALT").exists())

    def test_sudo_beside_it(self):
        self.release()
        (self.vm / "sudo").write_text('"builder", "x\\u001b[2J"')
        proc = self.run_cli("gpu", "on", "--yes")
        self.assertEqual(proc.returncode, 8, proc.stderr)
        self.assertIn("builder", proc.stderr)
        self.assertNotIn("[2J", proc.stderr)
        self.assertEqual(self.last(), ("failed", "sudo"))
        self.assertFalse((self.gpu / "python").exists(), "nothing was installed for that")

    def test_off_always_works(self):
        (self.vm / "state").write_text("Stopped\n")
        self.assertEqual(self.run_cli("gpu", "off").returncode, 0)

    def test_status_has_the_new_fields(self):
        found = json.loads(self.run_cli("status", "--json").stdout)
        self.assertEqual((found["gpu_state"], found["gpu_linked"], found["gpu_job"], found["gpu_helper"],
                          found["gpu_locked"]), ("off", False, None, False, False))
        self.release()
        self.assertRegex(self.run_cli("status").stdout, r"(?m)^  Use GPU: +off$")

    def test_uninstall(self):
        self.release()
        self.install()
        (self.gpu / "workspace").mkdir()
        (self.gpu / "LOCK").touch()
        proc = self.run_cli("uninstall", "--keep-vm", "--yes")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(sorted(path.name for path in self.gpu.iterdir() if not path.name.startswith("audit")),
                         ["LOCK", "ended", "workspace"])
        self.cli.parent.mkdir(exist_ok=True)
        shutil.copy(CLI, self.cli)              # it had removed itself
        proc = self.run_cli("uninstall", "--yes")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(self.home.exists())


DRIVER = '''\
"""The private Python of TestWhole: the real service and ctl, with a backend that trains nothing."""
import runpy, sys
args = sys.argv[1:]
assert args[0] == "-I", args
if args[1] == "-c":
    import os
    os.makedirs("@GPU@/venv/lib/site", exist_ok=True)
    print("@GPU@/venv/lib/site")
    sys.exit(0)
sys.path[:0] = @PATHS@
from cybertron_hostgpu import audit, service
from hostgpu_support import FakeBackend
service.load = lambda name, places: FakeBackend(places)
service.Service.__init__.__kwdefaults__.update(witness=lambda line: None, notifier=lambda key: True, pressure=lambda: 1)
audit.AuditLog.__init__.__kwdefaults__["witness"] = lambda line: None
sys.argv = [args[2], *args[3:]]
runpy.run_module(args[2], run_name="__main__", alter_sys=False)
'''

CLIENT = '''\
"""The control server of TestWhole: says hello, and sends what $VM/say holds."""
import json, os, sys, time
from pathlib import Path
sys.path[:0] = @PATHS@
from cybertron_common import hostgpu
from hostgpu_support import LORA, PROGRAM, CREATED
from cybertron_hostgpu.conformance import LinkClient
vm = Path(sys.argv[1])
client = LinkClient(Path("@GPU@/run/link.sock"), bytes.fromhex((vm / "key").read_text()))
while (vm / "on").exists() or not (vm / "was-on").exists():
    if (vm / "on").exists():
        (vm / "was-on").touch()
    client.ask("state")
    if (vm / "submit").exists():
        (vm / "submit").unlink()
        arguments = dict(LORA, name="long", iters=5000)
        device = json.loads((vm / "offer.json").read_text())["device"]["name"]
        answer = client.ask("submit", tool="gpu_lora_train", arguments=arguments, program=PROGRAM, created=CREATED,
                            approval="ap-1", digest=hostgpu.params_digest("gpu_lora_train", arguments, PROGRAM, CREATED,
                                                                          "mac-mlx", device))
        (vm / "answer").write_text(json.dumps(answer))
    time.sleep(0.1)
'''


class TestWhole(MacRig):
    """A click in Settings up to a running job, with the real service."""

    def setUp(self):
        super().setUp()
        paths = repr([str(REPO / name) for name in ("tests", "hostgpu", "common")])
        for name, text in (("driver.py", DRIVER), ("client.py", CLIENT)):
            (self.tmp / name).write_text(text.replace("@GPU@", str(self.gpu)).replace("@PATHS@", paths))
        # the command line has the words by which the launcher knows its service
        script = ('#!/bin/bash\ncase "$*" in *"-m venv"*) mkdir -p "%s/venv/bin"; cp "$0" "%s/venv/bin/python3"; exit 0 ;;'
                  ' *"-m pip"*) exit 0 ;; esac\nexec "%s" "%s" "$@"\n'
                  % (self.gpu, self.gpu, sys.executable, self.tmp / "driver.py"))
        self.release(python=script)
        self.extra = {"LINK_CLIENT": str(self.tmp / "client.py")}
        self.addCleanup(self.source, "gpu_turn_off test")

    def state(self) -> str:
        path = self.gpu / "state.json"
        return json.loads(path.read_text())["state"] if path.exists() else ""

    def service_pid(self) -> int:
        return int(self.source("gpu_service_pid").stdout or 0)

    def click_on(self):
        helper = self.helper(**self.extra)
        self.until(lambda: self.said("beside").get("nonce"), what="the first round")
        self.request("on", sha((self.vm / "offer.json").read_bytes()))
        self.until(lambda: self.last()[0] in ("done", "failed"), 60, "turning on")
        self.assertEqual(self.last(), ("done", ""), self.progress()[-3:])
        return helper

    def job(self) -> None:
        (self.vm / "submit").touch()
        self.until(lambda: (self.vm / "answer").exists(), what="the job")
        self.assertTrue(json.loads((self.vm / "answer").read_text()).get("ok", True), (self.vm / "answer").read_text())
        self.until(lambda: self.source("gpu_job").stdout, what="the running job")

    def test_on_a_job_and_off(self):
        self.click_on()
        self.assertIn(self.state(), ("on", "starting"))
        phases = [entry["phase"] for entry in self.progress()]
        self.assertEqual([word for number, word in enumerate(phases) if number == 0 or phases[number - 1] != word],
                         ["downloading", "installing", "starting", "testing", "starting", "done"])
        self.assertTrue(any("-O forward -R /run/cybertron-hostgpu/link/link.sock:%s/run/link.sock" % self.gpu in call
                            for call in self.calls()))
        key = (self.vm / "key").read_text()
        self.assertRegex(key, r"^[0-9a-f]{64}$")
        self.assertNotIn(key, "\n".join(self.calls()))         # never on a command line
        self.assertNotIn(key, (self.home / "logs" / "gpu.log").read_text())
        self.job()
        found = json.loads(self.run_cli("status", "--json").stdout)
        self.assertEqual((found["gpu_state"], found["gpu_linked"]), ("on", True))
        self.assertTrue(found["gpu_job"])
        # stopping the grid asks because of the job, and nobody is there to answer
        self.assertEqual(self.run_cli("stop").returncode, 130)
        self.assertEqual(self.run_cli("gpu", "pause").returncode, 0)
        self.until(lambda: self.state() == "paused", what="the pause")
        self.assertEqual(self.run_cli("gpu", "resume").returncode, 0)
        pid = self.service_pid()
        self.assertTrue(pid)
        self.request("off")
        self.until(lambda: self.last()[0] == "stopped", what="off")
        self.assertEqual((self.state(), self.service_pid()), ("off", 0))
        self.assertIn("gpu-link off", self.calls())
        self.assertFalse((self.vm / "on").exists())
        self.until(lambda: self.said("beside")["ended"] == "", what="the reason")

    def test_the_connection_is_made_again(self):
        """The machine of the programs was restarted."""
        self.click_on()
        before = len(self.progress())
        (self.vm / "on").unlink()
        self.until(lambda: len(self.progress()) > before and self.last()[0] in ("done", "failed"), 60, "the new connection")
        self.assertEqual([entry["phase"] for entry in self.progress()[before:]], ["starting", "done"])
        self.assertEqual(self.state(), "on")

    def test_off_in_the_terminal_is_told(self):
        self.click_on()
        self.until(lambda: self.said("beside")["ended"] == "", what="the first word")
        self.assertEqual(self.run_cli("gpu", "off").returncode, 0)
        self.until(lambda: self.said("beside")["ended"] == "owner", what="the reason")

    def test_the_helper_is_gone(self):
        helper = self.click_on()
        helper.send_signal(signal.SIGTERM)
        helper.wait(60)
        self.assertEqual((self.state(), self.service_pid()), ("off", 0))

    def test_a_program_gets_sudo(self):
        self.click_on()
        (self.vm / "sudo").write_text('"builder"')
        self.until(lambda: self.last() == ("stopped", "sudo"), what="off")
        self.assertEqual(self.progress()[-1]["detail"], "builder")
        self.assertEqual(self.service_pid(), 0)

    def test_the_service_dies(self):
        self.click_on()
        os.kill(self.service_pid(), signal.SIGKILL)
        self.until(lambda: self.last()[0] == "stopped", what="off")
        self.assertEqual(self.state(), "off")
        self.assertFalse((self.vm / "on").exists())
        self.until(lambda: self.said("beside")["ended"] == "failed", what="the reason")

    def test_the_server_never_says_hello(self):
        self.extra = {}
        self.helper()
        self.until(lambda: self.said("beside").get("nonce"), what="the first round")
        self.request("on", sha((self.vm / "offer.json").read_bytes()))
        self.until(lambda: self.last() == ("failed", "connection"), 60, "the failure")
        self.until(lambda: not self.service_pid(), what="the end of the service")
        self.until(lambda: not (self.vm / "on").exists(), what="the end of the connection")

    def test_stop_all_with_a_service_that_hangs(self):
        self.click_on()
        pid = self.service_pid()
        os.kill(pid, signal.SIGSTOP)
        self.addCleanup(lambda: subprocess.run(["/bin/kill", "-KILL", str(pid)], capture_output=True))
        began = time.monotonic()
        proc = self.run_cli("gpu", "stop-all")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertLess(time.monotonic() - began, 40)
        self.assertEqual((self.state(), self.service_pid()), ("halted", 0))

    def test_an_upgrade_turns_it_off_and_on_again(self):
        helper = self.click_on()
        self.job()
        self.source("gpu_before_upgrade")
        self.assertEqual(helper.wait(30), 0)
        self.assertEqual(self.service_pid(), 0)
        self.assertTrue((self.gpu / "COMEBACK").exists())
        self.assertIn("paused", (self.gpu / "jobs.json").read_text() if (self.gpu / "jobs.json").exists() else "paused")
        for name in ("was-on", "key"):
            (self.vm / name).unlink(missing_ok=True)
        before = len(self.progress())
        self.helper(**self.extra)
        self.until(lambda: self.progress()[before:] and self.last()[0] in ("done", "failed"), 60, "turning on again")
        self.assertEqual(self.last(), ("done", ""))
        self.until(lambda: not (self.gpu / "COMEBACK").exists(), what="the end of the wish")
        self.until(lambda: self.source("gpu_job").stdout, what="the job that goes on")

    @needs_ssh_keygen
    def test_an_upgrade_in_settings_turns_it_off_and_on_again(self):
        """The signed files arrive while a job runs: they are put in place, and the approved job goes on."""
        folder = self.tmp / "keys"
        folder.mkdir()
        key = Key(folder)
        share = self.home / "share"
        (share / "release-signers").write_text(key.line)
        files = {"VERSION": b"0.4.0\n", "cybertron": self.cli.read_bytes() + b"# the new one\n", "release-signers": key.line.encode()}
        for path in (*share.glob("gpu-*.json"), *(share / "hostgpu").rglob("*")):
            if path.is_file() and (path.parent.name != "cybertron_common" or path.name in ("__init__.py", "hostgpu.py")):
                files[str(path.relative_to(share))] = path.read_bytes()
        bundle = tar_of(sorted(files.items()))
        (self.vm / "bundle.tar").write_bytes(tar_of([("host-bundle.tar", bundle), ("host-bundle.tar.sig", key.sign(bundle, NAMESPACE))]))
        helper = self.click_on()
        self.job()
        # after the work the helper tells a new offer and a new nonce
        self.until(lambda: self.said("offer")["installed"] and
                   self.said("beside")["nonce"] == (self.gpu / "run" / "nonce").read_text(), what="the new offer")
        before, session = len(self.progress()), json.loads((self.gpu / "state.json").read_text())["session"]
        self.request("host-update", sha(bundle))
        self.until(lambda: [entry for entry in self.progress()[before:] if entry["phase"] in ("done", "failed")][1:], 60,
                   "the upgrade and turning on again")
        self.assertEqual([entry["phase"] for entry in self.progress()[before:] if entry["phase"] in ("done", "failed")], ["done"] * 2)
        self.assertIsNone(helper.poll())
        self.assertTrue(self.cli.read_bytes().endswith(b"# the new one\n"))
        self.assertNotEqual(json.loads((self.gpu / "state.json").read_text())["session"], session)
        self.until(lambda: self.source("gpu_job").stdout, what="the job that goes on")
        self.assertEqual([(job["approval"], job["state"]) for job in json.loads((self.gpu / "jobs.json").read_text())["jobs"]],
                         [("ap-1", "running")])


if __name__ == "__main__":
    unittest.main()
