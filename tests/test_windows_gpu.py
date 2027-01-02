"""The Windows side of Use GPU: what its scripts may never do, the inside of its distribution, and the link's relay.

PowerShell does not run here. windows/tests/Test-CybertronGpu.ps1 has its logic and runs on Windows; here are the
guarantees that can be read in the text, the shell script with stand-ins for what only Linux has, and the relay for real.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

import pytest

from cybertron_common import hostgpu
from cybertron_hostgpu import detect, relay
from test_windows_fixes import function_body, read, strip_comments

REPO = Path(__file__).resolve().parent.parent
WINDOWS = REPO / "windows"
GPU = read("Cybertron-Gpu.ps1")
CODE = strip_comments(GPU)
BASH = shutil.which("bash")


# -- the PowerShell texts ----------------------------------------------------------------------------------------

def test_the_same_sentences_as_in_python():
    block = re.search(r"^\$Texts = @\{\n(.*?)^\}", GPU, re.S | re.M).group(1)
    found = {key: one or two for key, one, two in re.findall(r"'([a-z-]+)'\s*= (?:'([^']*)'|\"([^\"]*)\")", block)}
    assert found == {key: text for key, text in detect.TEXTS.items() if key != "linux"}
    assert "$MinMemoryGb = %d" % hostgpu.MIN_MEMORY_GB in GPU


def test_every_word_it_uses_is_on_the_lists():
    situations = set(re.findall(r"New-Verdict '([a-z-]+)' ", CODE))
    assert situations == {"ready", "not-yet", "no-driver", "too-little-memory", "old-system", "wrong-gpu", "no-gpu"}
    assert situations <= set(hostgpu._OFFER["situation"])
    assert set(re.findall(r"New-Verdict '[a-z-]+' '([a-z-]+)'", CODE)) | {"windows-cuda-wsl"} <= set(hostgpu.BACKENDS)
    assert set(re.findall(r"Set-Failed '([a-z]+)'", CODE)) <= set(hostgpu.FAILURES)
    assert set(re.findall(r"Send-Progress '([a-z]+)'", CODE)) <= set(hostgpu.PHASES)
    verbs = {verb for line in re.findall(r"\$verbs \+?= (.*)", CODE) for verb in re.findall(r"'([a-z-]+)'", line)}
    assert verbs == set(hostgpu.REQUESTS) - {"host-update"}        # Windows files come with the installer
    assert set(hostgpu._OFFER) == set(re.findall(r"(?:^|;)\s*([a-z_]+) = ", function_body(GPU, "New-OfferText").rsplit("return (", 1)[1], re.M)) - {
        "name", "memory_gb", "gpu_cores"}


def test_request_forms_are_those_of_hostgpu():
    body = function_body(GPU, "ConvertFrom-Request")
    parts = {"$id": "[0-9a-f]{16}", "$nonce": "[0-9a-f]{32}"}
    forms = []
    for line in re.findall(r"^\s+\((.*)\)[,)]\)?$", body, re.M):
        forms.append("".join(parts.get(piece) or piece.strip("'") for piece in line.split(" + ")))
    assert len(forms) == 4
    samples = {"hex32": "a" * 32, "hex64": "b" * 64, "model": "small-4b"}
    for verb, kinds in hostgpu.REQUESTS.items():
        words = [samples["model"] if kind is hostgpu.MODEL_NAME else samples["hex64"] if kind is hostgpu.HEX64 else samples["hex32"] for kind in kinds]
        line = " ".join([verb, "c" * 16, *words])
        assert any(re.fullmatch(form, line) for form in forms), line
        for bad in (line + " x", line + "\n", line.upper(), " " + line, line.replace("c" * 16, "c" * 15)):
            assert not any(re.fullmatch(form, bad) for form in forms), bad
    assert r"'\A(?:' + $Pattern + ')\z'" in function_body(GPU, "Test-Form")         # a whole match, and not "$"


def test_nothing_from_a_distribution_becomes_a_command():
    assert not re.search(r"Invoke-Expression|\biex\b|ScriptBlock\]::Create|Add-Type -TypeDefinition|-EncodedCommand", CODE)
    bounded = function_body(GPU, "Invoke-Bounded")
    assert bounded.index("Test-Form $word") < bounded.index("Process]::Start")
    assert "$memory.Length -gt $MaxBytes" in bounded and "$process.Kill()" in bounded
    # Only a request in one of the forms, compared with what was published, starts something.
    body = function_body(GPU, "Receive-Request")
    order = ["ConvertFrom-Request $Line", "$request.verb -ceq 'off'", "$request.nonce -cne", "$closed -eq 'locked'",
             "Test-Count 'requests'", "$closed -eq 'halted'", "-not (Test-OfferAgreed $request.argument)", "Start-Work", "New-Nonce"]
    places = [body.index(piece) for piece in order]
    assert places == sorted(places)
    assert CODE.count("Start-Work $request.id") == 1
    # The agreed offer is the published one, or an earlier one whose install lists are still the same.
    agreed = function_body(GPU, "Test-OfferAgreed")
    checks = ["if ($Digest -ceq (Get-FileSha256 $file)) { return $true }", "@($script:OfferPrevious) -ccontains $Digest",
              "(Get-OfferBase) -ceq $script:OfferBase", "return $false"]
    places = [agreed.index(piece) for piece in checks]
    assert places == sorted(places)


def test_off_comes_first_and_needs_nothing():
    body = function_body(GPU, "Set-GpuOff")
    assert body.index("off-mark") < body.index("Stop-Saved 'work'") < body.index("Stop-GpuService")
    assert "Get-Closed" not in body and "Test-Count" not in body
    halt = function_body(GPU, "Set-GpuHalt")
    assert halt.index("'HALT'") < halt.index("Set-GpuOff")
    assert "Stop-GpuDistro" in function_body(GPU, "Stop-GpuService")


def test_the_server_is_told_why_it_is_off():
    assert "ended = (Get-Ended)" in function_body(GPU, "Send-Beside")
    off = function_body(GPU, "Set-GpuOff")
    assert off.index("Stop-Saved 'work'") < off.index("Set-Ended $Actor") < off.index("Stop-GpuService")
    owners = set(re.findall(r"'([a-z-]+)'", re.search(r"@\(([^)]*)\) -contains \$Actor\) \{ Write-Text \(Get-EndedMark\) 'owner'", CODE).group(1)))
    assert owners == {"terminal", "stop-all", "lock", "stop", "uninstall"}      # not "page", "upgrade", "sudo", "link" or "ended"
    from cybertron_hostgpu.service import OFF_TEXT
    assert owners - {"stop-all"} <= set(OFF_TEXT)
    on = function_body(GPU, "Invoke-TurnOn")
    assert on.index("Remove-Quietly (Get-EndedMark); [void](Send-Beside)") < on.index("Connect-Gpu 15") < on.index("Write-Text (Get-EndedMark) $ended")
    again = function_body(GPU, "Invoke-Relink")
    assert again.index("Send-Progress 'starting'") < again.index("Connect-Gpu 120") < again.index("Send-Progress 'done'")


def test_jobs_kept_over_an_upgrade_end_when_it_is_turned_off():
    from cybertron_hostgpu.service import ENDS_JOBS
    off = function_body(GPU, "Set-GpuOff")
    actors = re.search(r"@\(([^)]*)\) -contains \$Actor\) \{\s*Write-Text \(Get-EndJobsMark\)", off).group(1)
    assert tuple(re.findall(r"'([a-z-]+)'", actors)) == ENDS_JOBS
    start = function_body(GPU, "Start-GpuService")
    assert start.index("'alive'") < start.index("'mark', 'end-jobs'") < start.index("Remove-Quietly (Get-EndJobsMark)") < start.index("Start-Process")


def test_the_service_hears_of_the_helper_during_long_work():
    assert "if (-not $working) { Watch-Gpu } elseif (Test-On) { [void](Invoke-GpuTool $GpuAccount @('alive')) }" in function_body(GPU, "Invoke-Round")
    assert "'alive'" in function_body(GPU, "Watch-Gpu")


def test_a_lock_of_somebody_else_is_never_taken_back():
    assert CODE.count("'feature-lock', 'gpu', 'off'") == 1
    body = function_body(GPU, "Sync-GridLock")
    assert "if ($ours -and (Invoke-Grid @('feature-lock', 'gpu', 'off')).Ok)" in body
    assert body.index("-ne $false) { return }") < body.index("'gpu', 'on'") < body.index("Write-Text $mark")


def test_only_our_own_distribution_is_touched():
    assert "$GpuDistro = 'Cybertron-GPU'" in GPU
    for word in ("--terminate", "--unregister", "--import"):
        for line in CODE.splitlines():
            if "'%s'" % word in line:
                assert "@('%s', $GpuDistro" % word in line, line
    removal = function_body(GPU, "Remove-GpuDistro")
    assert removal.index("if (-not (Test-GpuDistro)) { return $true }") < removal.index("'--unregister'")
    assert "if (Test-GpuDistro)" in function_body(GPU, "Stop-GpuDistro")
    assert "Test-SameFolder (Get-DistroFolder $GpuDistro) $DistroDir" in GPU
    assert not re.search(r"--shutdown|--set-default|--set-version", CODE)
    uninstall = function_body(GPU, "Uninstall-Gpu")
    assert uninstall.index("if (-not $Data)") < uninstall.index("Remove-GpuDistro")
    assert "-Recurse" not in CODE


def test_no_port_and_no_shared_folder():
    assert not re.search(r"portproxy|TcpListener|HttpListener|New-NetFirewallRule|netsh|/mnt/|wslpath", CODE, re.I)
    assert "AF_INET" not in Path(relay.__file__).read_text()
    # The key is handed on through standard input; it is never an argument and never written down.
    connect = function_body(GPU, "Connect-Gpu")
    assert re.findall(r".*\$key\b.*", connect)[-1].strip().startswith("if (-not (Invoke-Grid @('gpu-link', 'on') ([Text.Encoding]")
    assert not re.search(r"Write-\w+[^\n]*\$key", connect)
    assert "[Console]::InputEncoding = New-Object Text.UTF8Encoding($false)" in GPU     # no mark in front of the bytes


def test_downloads_are_checked_before_anything_reads_them():
    body = function_body(GPU, "Get-ListedFile")
    assert body.index("$curl") < body.rindex("Get-FileSha256 $fresh) -ne $sha") < body.index("Move-Item")
    assert "--proto =https" in body and "-k" not in body.split() and "--insecure" not in body
    install = function_body(GPU, "Install-List")
    assert install.index("Test-Released $Table") < install.index("Get-ListedFiles")


def test_plain_words():
    """What people read says "this computer", never how it is built."""
    for text in re.findall(r"Set-Failed '[a-z]+' (?:'([^']+)'|\"([^\"]+)\")", CODE) + [
            (value, "") for value in re.findall(r"'[a-z]+'\s+= '(Use GPU[^']*|Cybertron [^']*)'", CODE)]:
        assert not re.search(r"bridge|grid\b|\bVM\b|WSL|socket|Mac\b|[A-Z]:\\", "".join(text)), text


def test_the_other_scripts():
    start, install = read("Start-Cybertron.ps1"), read("Install-Cybertron.ps1")
    main = start.split("if ($MyInvocation.InvocationName -eq '.') { return }")[1]
    assert main.index("Stop-GpuPart $config") < main.index("'--terminate'")
    assert main.index("Start-GpuHelper $config") < main.index("if ($NoBrowser)")          # also at logon
    assert "$Config.mode -ne 'wsl'" in function_body(start, "Get-GpuArguments")
    removal = function_body(install, "Invoke-Uninstall")
    # -RemoveDistro may be refused for the programs' distribution: until then the GPU's own one is only switched off.
    assert removal.index("'end'") < removal.index("Uninstall-FromWsl $settings") < removal.index("'-RemoveData'")
    assert "if ($RemoveDistro) { $words += '-RemoveData' }" in removal
    assert install.index("Invoke-GpuScript @('-Mode', 'end', '-KeepJobs')") < install.index("$result = Install-ViaWsl $settings")
    assert "Enter-Single 'gpu-helper'" in function_body(GPU, "Invoke-Helper")
    for name in ("Cybertron-Gpu.ps1", "gpu-distro.sh", "gpu-install.json", "gpu-models.json"):
        assert "'%s'" % name in install and (WINDOWS / name).is_file()


def check_pins(entries, models):
    """Every shipped pin names a real file: https, a size in bytes and a SHA-256."""
    import re
    assert entries
    for item in entries:
        assert re.fullmatch(r"[a-z0-9-]+", item["name"]) and isinstance(item["size_mb"], int) and item["files"]
        for f in item["files"]:
            assert f["url"].startswith("https://") and re.fullmatch(r"[0-9a-f]{64}", f["sha256"])
            assert isinstance(f["size"], int) and f["size"] > 0
            if not models:
                assert f["kind"] in ("rootfs", "runtime", "deb", "wheel", "folder")
                if f["kind"] == "wheel":
                    assert f["package"] and f["version"]


def test_lists_are_pinned_and_released_only_with_both_minimums():
    """A released Windows list needs min_driver and min_wsl; while one is empty it stays unreleased and "not yet"."""
    import re
    for name, lists in (("gpu-install.json", ("install", "converter")), ("gpu-models.json", ("models",))):
        table = json.loads((WINDOWS / name).read_text())
        assert table["format"] == 1 and isinstance(table["released"], bool)
        for one in lists:
            assert table[one]
            check_pins(table[one], one == "models")
            if one == "converter":
                for item in table[one]:
                    folders = [f for f in item["files"] if f["kind"] == "folder"]
                    assert len(folders) == 1
                    assert re.fullmatch(r"https://github\.com/ggml-org/llama\.cpp/archive/[0-9a-f]{40}\.tar\.gz", folders[0]["url"])
                    assert "sentencepiece" in {f.get("package") for f in item["files"] if f["kind"] == "wheel"}
    install = json.loads((WINDOWS / "gpu-install.json").read_text())
    models = json.loads((WINDOWS / "gpu-models.json").read_text())
    for value in (install["min_driver"], install["min_wsl"]):
        assert isinstance(value, str) and (value == "" or re.fullmatch(r"[0-9]+(\.[0-9]+){1,3}", value))
    assert install["min_driver"] == "572.61"
    if install["released"] or models["released"]:
        assert install["released"] is True and models["released"] is True
        assert install["min_driver"] and install["min_wsl"]
    else:
        # Without a documented WSL minimum the Windows list stays closed.
        assert install["min_wsl"] == ""
        assert models["released"] is False
    kinds = [f["kind"] for e in install["install"] for f in e["files"]]
    assert kinds.count("rootfs") == 1 and kinds.index("runtime") < kinds.index("wheel")


def test_the_service_finds_the_backend(tmp_path):
    from cybertron_hostgpu.backends import load
    from cybertron_hostgpu.backends.base import Places
    assert load("windows-cuda-wsl", Places(tmp_path)).name == "windows-cuda-wsl"


# -- the inside of the distribution -------------------------------------------------------------------------------

STUBS = {
    "sha256sum": 'exec "%s" -I -c "import hashlib,sys;print(hashlib.sha256(open(sys.argv[1],\'rb\').read()).hexdigest(), sys.argv[1])" "$1"' % sys.executable,
    "id": "exit 1", "useradd": 'echo "useradd $*" >> "$LOG"', "chown": 'echo "chown $*" >> "$LOG"',
    "dpkg": 'echo "dpkg $1" >> "$LOG"', "runuser": 'shift 3; exec "$@"',
}
# Stands in for the private Python: makes a venv, says where packages go, and notes the rest.
PYTHON = """#!/bin/sh
here="$(cd "$(dirname "$0")/../.." && pwd)"
[ "$1" = -I ] || exit 9
case "$2 $3" in
    "-m venv") mkdir -p "$4/bin" "$4/lib/site" && cp "$0" "$4/bin/python3" ;;
    "-c import"*) echo "$here/venv/lib/site" ;;
    *) echo "$* SECRET=${SECRET:-none}" >> "$here/calls" ;;
esac
"""


@pytest.fixture
def distro(tmp_path):
    if not BASH:
        pytest.skip("needs bash")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, text in STUBS.items():
        (stubs / name).write_text("#!/bin/sh\n%s\n" % text)
        (stubs / name).chmod(0o755)
    tool = tmp_path / "gpu-distro"
    shutil.copy(WINDOWS / "gpu-distro.sh", tool)
    tool.chmod(0o755)
    (tmp_path / "etc").mkdir()
    base = tmp_path.resolve() / "base"
    env = {"PATH": "%s:/usr/bin:/bin" % stubs, "LOG": str(tmp_path / "log"), "SECRET": "leaked", "CYBERTRON_GPU_BASE": str(base),
           "CYBERTRON_GPU_DATA": str(tmp_path / "data"), "CYBERTRON_GPU_ETC": str(tmp_path / "etc"), "CYBERTRON_GPU_ACCOUNT": "somebody"}

    def call(*words, data=b""):
        return subprocess.run([BASH, str(tool), *words], input=data, env=env, capture_output=True, timeout=60)
    call.base, call.data, call.etc, call.log = base, tmp_path / "data", tmp_path / "etc", tmp_path / "log"
    return call


def archive(path, files):
    with tarfile.open(path, "w:gz") as out:
        for name, text in files.items():
            source = path.parent / "one"
            source.write_text(text)
            source.chmod(0o755)
            out.add(source, name)
    return path.read_bytes()


def own_code(path):
    with tarfile.open(path, "w") as out:
        out.add(REPO / "hostgpu" / "cybertron_hostgpu", "./cybertron_hostgpu", filter=lambda one: None if "__pycache__" in one.name else one)
        out.add(REPO / "common" / "cybertron_common", "./cybertron_common", filter=lambda one: None if "__pycache__" in one.name else one)
    return path.read_bytes()


def take(distro, data):
    sha = hashlib.sha256(data).hexdigest()
    done = distro("take", sha, str(len(data)), data=data)
    assert done.returncode == 0, done.stderr
    return sha


def test_shell_script_has_unix_lines():
    raw = (WINDOWS / "gpu-distro.sh").read_bytes()
    assert b"\r" not in raw and raw.isascii()


def test_nothing_happens_in_another_distribution(distro):
    for words in (("code",), ("take", "a" * 64, "1"), ("install", "install"), ("remove-install",), ("remove-model", "x"), ("mark", "halt")):
        done = distro(*words)
        assert done.returncode == 1 and b"not the distribution" in done.stderr, words
    assert not distro.base.exists()


def test_setup_shuts_windows_out(distro):
    assert distro("setup").returncode == 0
    settings = (distro.etc / "wsl.conf").read_text()
    for section, line in (("automount", "enabled=false"), ("interop", "enabled=false"), ("boot", "systemd=false")):
        assert re.search(r"\[%s\]\n(?:[^\[]*\n)?%s\n" % (section, line), settings), section
    assert "useradd --system" in distro.log.read_text()
    assert (distro.data / "gpu").stat().st_mode & 0o777 == 0o700


def test_the_mark_is_where_the_service_looks(distro):
    from cybertron_hostgpu import state
    distro("setup")
    assert distro("alive").returncode == 0 and distro("mark", "end-jobs").returncode == 0
    assert (distro.data / "gpu" / state.END_JOBS).is_file()


def test_files_are_looked_at_again(distro):
    distro("setup")
    sha = take(distro, b"good")
    assert (distro.base / "downloads" / sha).read_bytes() == b"good"
    assert take(distro, b"good") == sha
    for words, data in ((("take", "a" * 64, "4"), b"evil"), (("take", hashlib.sha256(b"abc").hexdigest(), "9"), b"abc"),
                        (("take", "../" + "a" * 61, "1"), b"x"), (("take", sha, "-1"), b"x")):
        assert distro(*words, data=data).returncode == 1
    assert [path.name for path in (distro.base / "downloads").iterdir()] == [sha]


def test_install_model_and_removal(distro, tmp_path):
    distro("setup")
    runtime = take(distro, archive(tmp_path / "python.tgz", {"python/bin/python3": PYTHON}))
    wheel, deb = take(distro, b"wheel"), take(distro, b"deb")
    plan = "runtime %s python.tgz - -\ndeb %s bubblewrap.deb - -\nwheel %s torch-1-py3-none-any.whl torch 1\n" % (runtime, deb, wheel)
    done = distro("install", "install", data=plan.encode())
    assert done.returncode == 0, done.stderr
    assert "dpkg -i" in distro.log.read_text()
    calls = (distro.base / "calls").read_text()
    for word in ("--no-index", "--no-deps", "--require-hashes", "--only-binary :all:", "SECRET=none"):
        assert word in calls
    assert list((distro.base / "downloads").iterdir()) == [] and not list(distro.base.glob(".*"))
    assert distro("code", data=own_code(tmp_path / "code.tar")).returncode == 0
    assert (distro.base / "venv/lib/site/cybertron_hostgpu/relay.py").is_file()
    assert (distro.data / "share/hostgpu/cybertron_common/hostgpu.py").is_file()
    weights = take(distro, b"weights")
    done = distro("add-model", "tiny", data=("%s model.safetensors\n" % weights).encode())
    assert done.returncode == 0, done.stderr
    models = distro.data / "gpu/workspace/models"
    assert (models / "tiny/model.safetensors").read_bytes() == b"weights"
    assert "--name tiny" in (distro.base / "calls").read_text()
    for name in ("../gpu", "-x", "A", ""):
        assert distro("remove-model", name).returncode == 1
    assert distro("remove-model", "tiny").returncode == 0 and list(models.iterdir()) == []
    assert distro("remove-install").returncode == 0
    assert not (distro.base / "venv").exists() and models.is_dir()


@pytest.mark.parametrize("plan", ["wheel SHA ../../x torch 1\n", "wheel SHA x.whl torch;id 1\n", "script SHA x - -\n", "wheel %s x.whl t 1\n" % ("b" * 64)])
def test_a_damaged_list_installs_nothing(distro, plan):
    distro("setup")
    sha = take(distro, b"x")
    done = distro("install", "install", data=plan.replace("SHA", sha).encode())
    assert done.returncode == 1 and b"list is damaged" in done.stderr and not (distro.base / "venv").exists()


def test_the_official_llama_cpp_archive_becomes_the_converter(distro, tmp_path):
    distro("setup")
    top = "llama.cpp-" + "a" * 40
    good = {top + "/convert_hf_to_gguf.py": "# converter", top + "/conversion/__init__.py": "",
            top + "/gguf-py/gguf/__init__.py": "", top + "/models/templates/x.jinja": "x",
            top + "/LICENSE": "MIT", top + "/src/llama.cpp": "not needed"}

    def put(files):
        sha = take(distro, archive(tmp_path / "llama.tgz", files))
        return distro("install", "converter", data=("folder %s llama.tar.gz - -" % sha + chr(10)).encode())

    done = put(good)
    assert done.returncode == 0, done.stderr
    got = distro.base / "converter"
    assert (got / "convert_hf_to_gguf.py").read_text() == "# converter"
    assert (got / "models/templates/x.jinja").is_file() and not (got / "src").exists()
    assert (distro.data / "gpu/converter").is_symlink()
    for bad in ({k: v for k, v in good.items() if not k.endswith("convert_hf_to_gguf.py")},
                {k.replace(top, "llama.cpp-master"): v for k, v in good.items()},
                {**good, "other/file": "x"}):
        assert put(bad).returncode != 0
        assert (got / "convert_hf_to_gguf.py").read_text() == "# converter"
    assert not list(distro.base.glob(".unpack.*"))


def test_an_archive_with_more_than_its_folder_is_refused(distro, tmp_path):
    distro("setup")
    sha = take(distro, archive(tmp_path / "x.tgz", {"python/bin/python3": PYTHON, "other": "x"}))
    assert distro("install", "install", data=("runtime %s x.tgz - -\n" % sha).encode()).returncode == 1
    assert not (distro.base / "python").exists()


# -- the relay ------------------------------------------------------------------------------------------------------

@pytest.fixture
def link():
    """Both ends as processes, and threads that copy between them as the helper on Windows does."""
    with tempfile.TemporaryDirectory(prefix="ck-", dir="/tmp") as folder:
        server, service = folder + "/server", folder + "/service"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(service)
        listener.listen(8)
        ends = [subprocess.Popen([sys.executable, "-I", relay.__file__, *words], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
                for words in (("listen", server), ("connect", service))]

        def copy(source, target):
            try:
                while data := os.read(source.fileno(), 65536):
                    target.write(data)
                    target.flush()
            except OSError:
                pass
        for one, other in (ends, ends[::-1]):
            threading.Thread(target=copy, args=(one.stdout, other.stdin), daemon=True).start()
        end = time.monotonic() + 20
        while not os.path.exists(server) and time.monotonic() < end:
            time.sleep(0.02)

        def open_one():
            conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            conn.settimeout(20)
            conn.connect(server)
            other, _ = listener.accept()
            other.settimeout(20)
            return conn, other
        listener.settimeout(20)
        yield open_one, listener, ends, server
        for one in ends:
            one.kill()
            one.wait()
        listener.close()


def everything(conn, size):
    data = b""
    while len(data) < size:
        more = conn.recv(1 << 20)
        assert more
        data += more
    return data


def test_bytes_arrive_as_they_were_sent(link):
    conn, other = link[0]()
    data = os.urandom(3 << 20)
    threading.Thread(target=conn.sendall, args=(data,), daemon=True).start()
    assert everything(other, len(data)) == data
    other.sendall(b"small")
    assert conn.recv(100) == b"small"
    conn.shutdown(socket.SHUT_WR)
    assert other.recv(10) == b""
    other.sendall(b"last words")                # one side is done, the other one is not
    assert everything(conn, 10) == b"last words"
    other.close()
    assert conn.recv(10) == b""


def test_connections_do_not_mix_or_wait_for_each_other(link):
    slow, slow_other = link[0]()
    threading.Thread(target=lambda: slow.sendall(b"s" * (1 << 20)), daemon=True).start()       # nobody reads that yet
    conn, other = link[0]()
    conn.sendall(b"fast")
    assert other.recv(10) == b"fast"
    assert everything(slow_other, 1 << 20) == b"s" * (1 << 20)
    conn.close()
    assert other.recv(10) == b""
    slow.sendall(b"still there")
    assert everything(slow_other, 11) == b"still there"


def test_a_service_that_is_gone_closes_the_connection(link):
    _, listener, ends, server = link
    listener.close()
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(20)
    conn.connect(server)
    assert conn.recv(10) == b"" and ends[0].poll() is None


def test_only_the_account_itself_can_open_it(link):
    assert os.stat(link[3]).st_mode & 0o177 == 0


def test_without_the_helper_both_ends_stop(link):
    _, _, ends, _ = link
    ends[1].kill()
    ends[0].stdin.close()
    assert ends[0].wait(20) in (0, 1)


def test_what_is_not_a_frame_ends_the_relay():
    for data in (b"X" + b"\0" * 8, b"D" + b"\0" * 4 + b"\xff" * 4, b"O" + b"\0" * 4 + b"\0\0\0\1x"):
        done = subprocess.run([sys.executable, "-I", relay.__file__, "connect", "/nonexistent/x"], input=data, capture_output=True, timeout=20)
        assert done.returncode == 0 and done.stdout == b""
    assert subprocess.run([sys.executable, "-I", relay.__file__, "connect", "relative"], capture_output=True).returncode == 2
