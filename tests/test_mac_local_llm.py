"""The local model on macOS: mac/local-llm-models.json, `cybertron local-llm` and
mac/register-provider.py.

Nothing here talks to a real Ollama or a real VM: the table is checked statically, the budget
arithmetic by sourcing the CLI, the command against stubs (limactl, ollama and a fake Ollama API),
and register-provider.py against the real control server of the test harness.
"""
from __future__ import annotations

import asyncio
import json
import os
import platform
import pty
import re
import shutil
import subprocess
import sys
import tempfile
import termios
import textwrap
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from local_llm_table_checks import check_common, load, models
from test_foundation_support import Harness
from test_mac_scripts import BASH, CLI, STUB_LIMACTL, SYSTEM_BASH, cli_text, code_lines, function_body

REPO = Path(__file__).resolve().parent.parent
MAC = REPO / "mac"
TABLE = MAC / "local-llm-models.json"
REGISTER = MAC / "register-provider.py"
IS_ARM_MAC = sys.platform == "darwin" and platform.machine() == "arm64"


class TestMacModelTable(unittest.TestCase):
    def setUp(self):
        self.table = load(TABLE)

    def test_shared_invariants(self):
        check_common(self, self.table)

    def test_mac_specifics(self):
        t = self.table
        self.assertEqual(t["platform"], "mac")
        self.assertEqual(t["budget"]["macos_reserve_gb"], 6)
        self.assertEqual(t["budget"]["max_fraction"], 0.70)
        self.assertEqual(t["ollama"]["brew_cask"], "ollama")
        self.assertEqual(t["ollama"]["download_url"], "https://ollama.com/download/mac")
        self.assertEqual([x["id"] for x in t["tiers"]], ["mac-6", "mac-8", "mac-12", "mac-16", "mac-24", "mac-32", "mac-48"])
        for tier in t["tiers"]:
            self.assertTrue(tier["label"].startswith("A Mac with"), tier["label"])
            self.assertNotIn("min_ram_gb", tier)
            n = int(tier["id"].split("-")[1])
            self.assertEqual(tier["min_usable_gpu_gb"], n - 1)
        text = TABLE.read_text(encoding="ascii").lower()
        for word in ("graphics card", "gpu memory", "the card", "winget"):
            self.assertNotIn(word, text)
        self.assertNotIn("graphics", t["floor"]["message"].lower())

    def test_tiers_up_to_32_match_the_windows_table(self):
        windows = load(REPO / "windows" / "local-llm-models.json")
        by_id = {x["id"]: x for x in windows["tiers"]}
        for tier in self.table["tiers"]:
            n = tier["id"].split("-")[1]
            if int(n) > 32:
                continue
            twin = by_id["gpu-" + n]
            self.assertEqual(tier["min_usable_gpu_gb"], twin["min_usable_gpu_gb"])
            self.assertEqual(tier["below_floor"], twin["below_floor"])
            for mine, theirs in zip(tier["models"], twin["models"]):
                for key in ("tag", "download_gb", "context_tokens", "max_context_tokens", "max_output_tokens",
                            "est_memory_gb", "tools", "vision"):
                    self.assertEqual(mine[key], theirs[key], "%s %s" % (tier["id"], key))

    def test_top_tier_was_chosen_for_macs(self):
        top = self.table["tiers"][-1]
        self.assertEqual(top["min_usable_gpu_gb"], 47)
        self.assertGreaterEqual(top["models"][0]["context_tokens"], 131072)
        self.assertTrue(any(m["vision"] for m in top["models"]))


def bash(script, env=None):
    return subprocess.run([SYSTEM_BASH, "-c", script], capture_output=True, text=True, env=env, timeout=60)


@unittest.skipUnless(BASH, "bash not available")
class TestBudget(unittest.TestCase):
    def test_usable_memory(self):
        # (RAM, VM memory) -> usable: min(0.70 x RAM, RAM - VM - 6)
        for ram, vm, want in ((16, 4, "6.0"), (24, 6, "12.0"), (32, 8, "18.0"), (64, 16, "42.0"),
                              (8, 4, "0.0"), (128, 16, "89.6")):
            proc = bash('source "%s"; llm_usable %d %d 0.70 6' % (CLI, ram, vm))
            self.assertEqual(proc.stdout, want, (ram, vm, proc.stderr))

    def test_tier_choice(self):
        env = dict(os.environ, HOME=tempfile.gettempdir())
        for usable, tier in (("0.0", "-1"), ("4.7", "-1"), ("4.8", "0"), ("6.0", "0"), ("12.0", "2"),
                             ("18.0", "3"), ("42.0", "5"), ("46.8", "6"), ("89.6", "6")):
            proc = bash('source "%s"; LLM_TABLE="%s"; llm_tier %s' % (CLI, TABLE, usable), env)
            self.assertEqual(proc.stdout, tier, (usable, proc.stderr))

    def test_alias_names(self):
        proc = bash('source "%s"; llm_alias_for qwen3.5:4b-q4_K_M; echo; llm_alias_for library/gpt-oss:20b' % CLI)
        self.assertEqual(proc.stdout.split(), ["cybertron-qwen3.5-4b-q4_k_m", "cybertron-library-gpt-oss-20b"])

    def test_reserve_lowers_the_safe_maximum(self):
        tmp = tempfile.mkdtemp()
        try:
            env = dict(os.environ, HOME=tmp, CYBERTRON_HOME=tmp + "/ct")
            os.makedirs(tmp + "/ct")
            base = bash('source "%s"; mem_soft_max' % CLI, env).stdout
            Path(tmp, "ct", "local-llm").write_text("MODEL=x:1\nEST_MEMORY_GB=19\n")
            reserved = bash('source "%s"; mem_soft_max' % CLI, env).stdout
            self.assertEqual(int(base) - int(reserved), 19)
        finally:
            shutil.rmtree(tmp)


class TestCliStatic(unittest.TestCase):
    def setUp(self):
        self.text = cli_text()
        self.code = "\n".join(code_lines(self.text))

    def test_the_link_is_exactly_one_loopback_port(self):
        self.assertIn('LLM_FORWARD="127.0.0.1:$OLLAMA_PORT:127.0.0.1:$OLLAMA_PORT"', self.text)
        self.assertIn("OLLAMA_PORT=11434", self.text)
        self.assertIn('LLM_BASE_URL="http://127.0.0.1:$OLLAMA_PORT/v1"', self.text)
        link = function_body(self.text, "llm_link")
        self.assertIn('llm_ssh -O forward -R "$LLM_FORWARD"', link)
        self.assertIn('"sshd"', link)          # the listener must be ours, not a squatter's
        self.assertIn('-O cancel -R "$LLM_FORWARD"', link)
        self.assertEqual(self.code.count('-R "$LLM_FORWARD"'), 3)  # forward, cancel on squatter, unlink
        # The only other link is the one of Use GPU: from a socket to a socket, with no port at either end.
        self.assertEqual(len(re.findall(r"(?<!cp )-R ", self.code)), 3 + self.code.count('-R "$GPU_FORWARD"'))
        self.assertIn('GPU_FORWARD="$GPU_VM_SOCK:$GPU_SOCK"', self.text)
        self.assertRegex(self.text, r'GPU_VM_SOCK="/[a-z/.-]+"\nGPU_SOCK="\$GPU_RUN/[a-z.]+"\n')
        self.assertNotIn("-L ", self.code)
        self.assertNotRegex(self.code, r"hostLoopback *=")         # the VM keeps host loopback closed
        self.assertNotIn("0.0.0.0", self.code)
        self.assertIn('ssh -F "$INSTANCE_DIR/ssh.config"', self.text)

    def test_start_reapplies_and_status_reports(self):
        self.assertIn("llm_relink", function_body(self.text, "cmd_start"))
        status = function_body(self.text, "cmd_status")
        self.assertIn("llm_guest_version", status)
        self.assertIn("llm_guest_listeners", status)
        self.assertIn('"local_llm": %s, "local_llm_link": %s', status)

    def test_ollama_is_never_installed_or_reconfigured(self):
        for word in ("launchctl setenv", "OLLAMA_HOST=0", "OLLAMA_ORIGINS", "defaults write"):
            self.assertNotIn(word, self.code)
        self.assertIn('ollama_() { OLLAMA_HOST="${OLLAMA_URL#http://}" "$OLLAMA" "$@"; }', self.text)
        runs = re.findall(r'ollama_ (\w+)', self.code)
        self.assertEqual(set(runs), {"list", "pull", "create", "ps", "rm"})
        self.assertNotRegex(self.code, r'"\$OLLAMA" (pull|rm|create)')
        local = function_body(self.text, "cmd_local_llm")
        self.assertLess(local.index('confirm "Download it now?"'), local.index('ollama_ pull'))
        self.assertLess(local.index('confirm "Go ahead?"'), local.index('ollama_ create'))
        self.assertLess(local.index('if [ "$dry" -eq 1 ]; then\n        step "What a real run'), local.index("ollama_ pull"))
        remove = function_body(self.text, "llm_remove")
        self.assertIn('ollama_ rm "$alias"', remove)        # only our alias, never the model
        self.assertNotRegex(remove, r'ollama_ rm "\$model"')
        self.assertIn("NOT removed", remove)

    def test_tags_belong_in_the_table(self):
        for _, model in models(load(TABLE)):
            self.assertNotIn(model["tag"], self.code)

    def test_relink_makes_the_link_before_asking_ollama(self):
        body = function_body(self.text, "llm_relink")
        self.assertLess(body.index("llm_link"), body.index("ollama_wake"))
        self.assertNotRegex(body.split("llm_link", 1)[0], r"ollama_")

    def test_the_url_override_is_a_test_hook_only(self):
        self.assertRegex(self.text, r"# CYBERTRON_OLLAMA_URL is a test hook[^\n]*\n# [^\n]*always targets the Mac's 127.0.0.1:11434")
        self.assertNotIn("OLLAMA_URL", function_body(self.text, "llm_link"))
        # the app is only started for the real address
        wake = function_body(self.text, "ollama_wake")
        self.assertLess(wake.index('[ "$OLLAMA_URL" = "http://127.0.0.1:$OLLAMA_PORT" ] || return 1'), wake.index("open -ga Ollama"))

    def test_provider_registration_goes_through_the_vm(self):
        self.assertIn('guest python3 - "$@" < "$script"', self.text)
        self.assertIn("register-provider.py", function_body(self.text, "install_cli"))
        self.assertIn("local-llm-models.json", function_body(self.text, "install_cli"))


def write_exe(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o755)


class FakeOllama(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, body):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        tags = {"models": [{"name": n, "size": s, "details": {"families": None}}
                           for n, s in getattr(self.server, "tags", {}).items()]}
        self._json({"/api/version": {"version": "0.0.1-test"}, "/api/tags": tags}.get(self.path, {}))

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        caps = ["completion", "tools"] if body.get("model") != "notools:1b" else ["completion"]
        if "-text-" in body.get("model", ""):       # a base build
            caps = ["completion"]
        self._json({"capabilities": caps})


@unittest.skipUnless(BASH, "bash not available")
class TestLocalLlmDry(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        write_exe(self.bin / "limactl", STUB_LIMACTL)
        self.log = self.tmp / "calls.log"
        self.ct = self.home / ".cybertron-test"
        inst = self.ct / "lima" / "cybertron"
        inst.mkdir(parents=True)
        (inst / "lima.yaml").write_text("# stub\n")
        (self.ct / "config").write_text("PORT=7717\nLIMACTL=%s\n" % (self.bin / "limactl"))
        self.ollama_dir = self.tmp / "ollama-bin"
        self.ollama_dir.mkdir()
        write_exe(self.ollama_dir / "ollama", '#!/bin/bash\necho "ollama $*" >> "$STUB_LOG"\n'
                  'if [ "$1" = list ]; then printf "NAME ID SIZE MODIFIED\\nqwen3:4b abc 2.5GB now\\n"; fi\n')
        self.server = None

    def tearDown(self):
        if self.server:
            self.server.shutdown()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def fake_api(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeOllama)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return "http://127.0.0.1:%d" % self.server.server_address[1]

    def run_cli(self, *args, ollama=True, api="http://127.0.0.1:9"):
        env = {
            "HOME": str(self.home), "PATH": "%s:/usr/bin:/bin:/usr/sbin:/sbin" % self.bin,
            "CYBERTRON_HOME": str(self.ct), "STUB_LOG": str(self.log), "CYBERTRON_NO_OPEN": "1",
            "CYBERTRON_LIMA_FALLBACKS": "", "CYBERTRON_NO_HELPER": "1", "CYBERTRON_OLLAMA_URL": api,
            "CYBERTRON_SECURITY": "/usr/bin/false",
            "CYBERTRON_OLLAMA_FALLBACKS": str(self.ollama_dir / "ollama") if ollama else "",
        }
        return subprocess.run([SYSTEM_BASH, str(CLI), "local-llm"] + list(args), env=env, capture_output=True,
                              text=True, stdin=subprocess.DEVNULL, timeout=60)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_usage_errors(self):
        self.assertEqual(self.run_cli("--model", "Bad Tag!").returncode, 2)
        self.assertEqual(self.run_cli("--context", "100").returncode, 2)
        self.assertEqual(self.run_cli("--context", "x").returncode, 2)
        self.assertEqual(self.run_cli("--frob").returncode, 2)

    def test_not_installed(self):
        shutil.rmtree(self.ct)
        self.assertEqual(self.run_cli("--dry-run").returncode, 6)

    def test_remove_without_state(self):
        proc = self.run_cli("--remove", "--yes")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("nothing to remove", proc.stdout)

    @unittest.skipUnless(IS_ARM_MAC, "the recommendation needs an Apple silicon Mac (sysctl)")
    def test_no_ollama(self):
        proc = self.run_cli("--dry-run", ollama=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("brew install --cask ollama", proc.stdout)
        self.assertIn("https://ollama.com/download/mac", proc.stdout)
        proc = self.run_cli("--yes", ollama=False)
        self.assertEqual(proc.returncode, 3, proc.stderr)
        self.assertFalse((self.ct / "local-llm").exists())
        self.assertFalse([c for c in self.calls() if c.startswith("ollama")])

    @unittest.skipUnless(IS_ARM_MAC, "the recommendation needs an Apple silicon Mac (sysctl)")
    def test_dry_run_changes_nothing(self):
        api = self.fake_api()
        proc = self.run_cli("--dry-run", "--model", "qwen3:4b", api=api)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for needle in ("Looking at this Mac", "usable for a model", "Ollama 0.0.1-test",
                       "already downloaded; Ollama says it can call tools: yes",
                       "cybertron-qwen3-4b (FROM qwen3:4b, PARAMETER num_ctx", "nothing was changed",
                       "VM 127.0.0.1:11434 -> this Mac's 127.0.0.1:11434"):
            self.assertIn(needle, proc.stdout)
        self.assertNotIn("ollama pull", proc.stdout.split("What a real run")[1])
        self.assertEqual([c for c in self.calls() if c.startswith("ollama")], ["ollama list"])
        self.assertFalse((self.ct / "local-llm").exists())
        self.assertFalse([c for c in self.calls() if c.startswith(("shell", "edit", "start", "stop"))])

    @unittest.skipUnless(IS_ARM_MAC, "the recommendation needs an Apple silicon Mac (sysctl)")
    def test_ollama_not_answering(self):
        proc = self.run_cli("--dry-run")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("does not answer", proc.stdout)

    @unittest.skipUnless(IS_ARM_MAC, "the recommendation needs an Apple silicon Mac (sysctl)")
    def test_download_needs_a_yes(self):
        api = self.fake_api()
        proc = self.run_cli("--model", "qwen3:8b", api=api)      # not "downloaded" by the stub
        self.assertEqual(proc.returncode, 130, proc.stderr)
        self.assertIn("ollama pull qwen3:8b", proc.stdout)
        self.assertNotIn("ollama pull qwen3:8b", self.calls())
        self.assertFalse((self.ct / "local-llm").exists())

    @unittest.skipUnless(IS_ARM_MAC, "the recommendation needs an Apple silicon Mac (sysctl)")
    def test_model_without_tools_is_refused(self):
        api = self.fake_api()
        (self.ollama_dir / "ollama").write_text('#!/bin/bash\necho "ollama $*" >> "$STUB_LOG"\n'
                                                'if [ "$1" = list ]; then printf "NAME\\nnotools:1b\\n"; fi\n')
        proc = self.run_cli("--model", "notools:1b", "--yes", api=api)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("cannot call tools", proc.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith("ollama create")])


@unittest.skipUnless(BASH, "bash not available")
class TestRelinkAndStatus(unittest.TestCase):
    """start re-makes the link even when Ollama does not answer; status tells the two apart."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        write_exe(self.bin / "limactl", STUB_LIMACTL)
        self.log = self.tmp / "calls.log"
        self.ct = self.home / ".cybertron-test"
        inst = self.ct / "lima" / "cybertron"
        inst.mkdir(parents=True)
        (inst / "lima.yaml").write_text("# stub\n")
        (self.ct / "config").write_text("PORT=1\nLIMACTL=%s\nVERSION=0.0.0\nINSTALLED_AT=x\n" % (self.bin / "limactl"))
        (self.ct / "local-llm").write_text("MODEL=qwen3:4b\nALIAS=cybertron-qwen3-4b\nPROVIDER_ID=3\n")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self, **extra):
        env = {"HOME": str(self.home), "PATH": "%s:/usr/bin:/bin:/usr/sbin:/sbin" % self.bin,
               "CYBERTRON_HOME": str(self.ct), "STUB_LOG": str(self.log), "CYBERTRON_NO_OPEN": "1",
               "CYBERTRON_SECURITY": "/usr/bin/false",
               "CYBERTRON_LIMA_FALLBACKS": "", "CYBERTRON_OLLAMA_URL": "http://127.0.0.1:9",
               "CYBERTRON_NO_HELPER": "1", "CYBERTRON_OLLAMA_FALLBACKS": ""}
        env.update(extra)
        return env

    def relink(self, link_ok=True):
        script = ('source "%s"; llm_link() { echo LINKED >> "$STUB_LOG"; return %d; }; llm_relink'
                  % (CLI, 0 if link_ok else 1))
        return subprocess.run([SYSTEM_BASH, "-c", script], env=self.env(), capture_output=True, text=True, timeout=60)

    def test_relink_without_ollama_still_links(self):
        proc = self.relink()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("LINKED", self.log.read_text())
        self.assertIn("local model linked (cybertron-qwen3-4b), but Ollama does not answer", proc.stderr)
        self.assertIn("the link stays", proc.stderr)

    def test_relink_with_ollama(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), FakeOllama)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            script = 'source "%s"; llm_link() { return 0; }; llm_relink' % CLI
            env = self.env(CYBERTRON_OLLAMA_URL="http://127.0.0.1:%d" % server.server_address[1])
            proc = subprocess.run([SYSTEM_BASH, "-c", script], env=env, capture_output=True, text=True, timeout=60)
        finally:
            server.shutdown()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("local model linked (cybertron-qwen3-4b)", proc.stdout)
        self.assertEqual(proc.stderr, "")

    def test_relink_failure_never_fails_start(self):
        proc = self.relink(link_ok=False)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("its local model is not reachable", proc.stderr)

    def status(self, ss="", curl=""):
        proc = subprocess.run([SYSTEM_BASH, str(CLI), "status"], env=self.env(STUB_STATE="Running", STUB_SS=ss, STUB_CURL=curl),
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
        js = subprocess.run([SYSTEM_BASH, str(CLI), "status", "--json"],
                            env=self.env(STUB_STATE="Running", STUB_SS=ss, STUB_CURL=curl),
                            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
        return proc.stdout, json.loads(js.stdout)

    def test_status_wording(self):
        sshd = 'LISTEN 0 128 127.0.0.1:11434 0.0.0.0:* users:(("sshd",pid=900,fd=9))'
        text, js = self.status(ss=sshd, curl='{"version":"0.9.1"}')
        self.assertIn("cybertron-qwen3-4b, linked (the VM reaches Ollama 0.9.1)", text)
        self.assertEqual((js["local_llm_link"], js["local_llm_ollama"]), (True, True))
        text, js = self.status(ss=sshd)
        self.assertIn("cybertron-qwen3-4b, linked, Ollama is not running on this Mac", text)
        self.assertEqual((js["local_llm_link"], js["local_llm_ollama"]), (True, False))
        text, js = self.status(ss='LISTEN 0 5 127.0.0.1:11434 0.0.0.0:* users:(("python3",pid=77,fd=3))',
                               curl='{"version":"fake"}')
        self.assertIn('NOT linked: inside the VM "python3" holds 127.0.0.1:11434', text)
        self.assertEqual((js["local_llm_link"], js["local_llm_ollama"]), (False, None))
        text, js = self.status()
        self.assertIn("cybertron-qwen3-4b, NOT linked (make the link again with:", text)
        self.assertEqual((js["local_llm_link"], js["local_llm_ollama"]), (False, None))


class TestRegisterProvider(unittest.IsolatedAsyncioTestCase):
    """mac/register-provider.py against the real control server (fake runtime)."""

    async def run_script(self, port, *args):
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-", *args, "--port", str(port), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env={"PATH": os.environ.get("PATH", "")})
        out, err = await proc.communicate(REGISTER.read_bytes())
        values = dict(line.split("=", 1) for line in out.decode().splitlines() if "=" in line)
        return proc.returncode, values, err.decode()

    def register_args(self, model="cybertron-a", pid=0):
        return ("register", "--base-url", "http://127.0.0.1:11434/v1", "--model", model, "--context", "16384",
                "--max-output", "4096", "--vision", "0", "--id", str(pid))

    async def test_register_update_test_delete(self):
        h = await Harness.start(auth_mode="none")
        try:
            port = h.client.port
            rc, out, err = await self.run_script(port, *self.register_args())
            self.assertEqual(rc, 0, err)
            self.assertEqual(out["ACTION"], "created")
            pid = int(out["PROVIDER_ID"])
            providers = (await h.call("GET", "/api/providers"))["providers"]
            self.assertEqual(len(providers), 1)
            p = providers[0]
            self.assertEqual((p["name"], p["base_url"], p["model"], p["context_tokens"], p["max_output_tokens"], p["protocol"]),
                             ("Local (Ollama on this Mac)", "http://127.0.0.1:11434/v1", "cybertron-a", 16384, 4096, "openai"))
            # again, even without the remembered id: updated, never a second provider
            for remembered in (pid, 0):
                rc, out, err = await self.run_script(port, *self.register_args(model="cybertron-b", pid=remembered))
                self.assertEqual((rc, out["ACTION"], int(out["PROVIDER_ID"])), (0, "updated", pid), err)
            providers = (await h.call("GET", "/api/providers"))["providers"]
            self.assertEqual([(x["id"], x["model"]) for x in providers], [(pid, "cybertron-b")])
            # another provider with another URL is never touched
            await h.call("POST", "/api/providers", {"name": "Cloud", "base_url": "https://llm.example/v1", "model": "m"},
                         expect=201)
            rc, out, err = await self.run_script(port, "test", "--id", str(pid))
            self.assertIn("OK", out, err)
            self.assertIn("TOOLS_OK", out)
            # without the remembered id nothing is deleted (nothing is guessed)
            rc, out, err = await self.run_script(port, "delete", "--base-url", "http://127.0.0.1:11434/v1", "--id", "0")
            self.assertEqual((rc, out["ACTION"]), (0, "none"), err)
            self.assertEqual(len((await h.call("GET", "/api/providers"))["providers"]), 2)
            rc, out, err = await self.run_script(port, "delete", "--base-url", "http://127.0.0.1:11434/v1",
                                                 "--id", str(pid))
            self.assertEqual((rc, out["ACTION"], out["PROVIDER_NAME"]), (0, "deleted", "Local (Ollama on this Mac)"), err)
            names = [x["name"] for x in (await h.call("GET", "/api/providers"))["providers"]]
            self.assertEqual(names, ["Cloud"])
            rc, out, err = await self.run_script(port, "delete", "--base-url", "http://127.0.0.1:11434/v1",
                                                 "--id", str(pid))
            self.assertEqual((rc, out["ACTION"]), (0, "none"), err)
        finally:
            await h.close()

    async def test_a_users_own_provider_is_never_taken_over(self):
        h = await Harness.start(auth_mode="none")
        try:
            port = h.client.port
            mine = (await h.call("POST", "/api/providers", {"name": "My Ollama", "base_url": "http://127.0.0.1:11434/v1",
                                                            "model": "llama3", "protocol": "openai"}, expect=201))
            mine_id = mine.get("provider", mine)["id"]
            rc, out, err = await self.run_script(port, *self.register_args())
            self.assertEqual((rc, out["ACTION"], out["PROVIDER_NAME"]), (0, "created", "Local (Ollama on this Mac)"), err)
            pid = int(out["PROVIDER_ID"])
            self.assertNotEqual(pid, mine_id)
            providers = {x["id"]: x for x in (await h.call("GET", "/api/providers"))["providers"]}
            self.assertEqual(providers[mine_id]["model"], "llama3")
            # the user renames ours: still ours by its id, and the real name is printed
            await h.call("PUT", "/api/providers/%d" % pid, {"name": "Mac model"})
            rc, out, err = await self.run_script(port, *self.register_args(model="cybertron-c", pid=pid))
            self.assertEqual((rc, out["ACTION"], int(out["PROVIDER_ID"]), out["PROVIDER_NAME"]),
                             (0, "updated", pid, "Mac model"), err)
            # ... but without the id a renamed one is not found again: a new one is made
            rc, out, err = await self.run_script(port, *self.register_args(model="cybertron-d", pid=0))
            self.assertEqual(out["ACTION"], "created", err)
            third = int(out["PROVIDER_ID"])
            # the remembered provider now points elsewhere: neither updated nor deleted
            await h.call("PUT", "/api/providers/%d" % third, {"base_url": "https://llm.example/v1"})
            rc, out, err = await self.run_script(port, "delete", "--base-url", "http://127.0.0.1:11434/v1",
                                                 "--id", str(third))
            self.assertEqual((rc, out["ACTION"]), (0, "none"), err)
            rc, out, err = await self.run_script(port, *self.register_args(model="cybertron-e", pid=third))
            self.assertEqual(out["ACTION"], "created", err)
            after = {x["id"]: x for x in (await h.call("GET", "/api/providers"))["providers"]}
            self.assertEqual(after[third]["base_url"], "https://llm.example/v1")
            self.assertEqual(after[mine_id]["model"], "llama3")
        finally:
            await h.close()

    async def test_program_checks_against_the_real_server(self):
        h = await Harness.start(auth_mode="none")
        try:
            port = h.client.port
            other = await h.make_provider(name="Cloud", model="model-a")
            ours = await h.make_provider(name="Ours", base_url="http://127.0.0.1:11434/v1", model="model-a")
            program = await h.make_program("Scout", model="test")
            pid, ours_id = str(program["id"]), str(ours["id"])
            rc, out, err = await self.run_script(port, "default-check", "--id", ours_id)
            self.assertEqual((rc, out["STATE"], out["DEFAULT_ID"]), (0, "working", str(other["id"])), err)
            rc, out, err = await self.run_script(port, "default-set", "--id", ours_id)
            self.assertEqual(rc, 0, err)
            rc, out, err = await self.run_script(port, "programs-check", "--id", ours_id)
            self.assertIn('Scout\tits Model override is "test"', out["PROGRAM"], err)
            rc, out, err = await self.run_script(port, "programs-fix", "--id", ours_id, "--programs", pid)
            self.assertEqual(rc, 0, err)
            self.assertIsNone((await h.call("GET", "/api/programs/" + pid))["program"]["model"])
            rc, out, err = await self.run_script(port, "programs-using", "--id", ours_id)
            self.assertEqual((out["TOTAL"], out["PROGRAM"].split("\t")[:2]), ("1", [pid, "Scout"]), err)
            rc, out, err = await self.run_script(port, "program-test", "--id", pid)
            self.assertEqual((rc, out["OK"], out["TOOLS_OK"]), (0, "1", "1"), err)
            # the fake runtime never answers; the message is really in the chat
            rc, out, err = await self.run_script(port, "program-say", "--id", pid, "--wait", "1")
            self.assertEqual(out["RESULT"], "timeout", err)
            messages = (await h.call("GET", "/api/programs/%s/messages" % pid))["messages"]
            self.assertEqual([m["content"] for m in messages], ["Reply with the single word OK."])
        finally:
            await h.close()

    async def test_password_mode_says_so(self):
        h = await Harness.start(auth_mode="password")
        try:
            rc, out, err = await self.run_script(h.client.port, *self.register_args())
            self.assertEqual(rc, 3, err)
            self.assertEqual(out.get("NEEDS_LOGIN"), "1")
        finally:
            await h.close()

    def test_stdlib_only(self):
        text = REGISTER.read_text(encoding="utf-8")
        imports = set(re.findall(r"^(?:import|from) (\w+)", text, flags=re.M))
        self.assertEqual(imports, {"argparse", "json", "sys", "time", "urllib"})
        self.assertIn("ProxyHandler({})", text)
        self.assertIn('"X-Cybertron", "1"', text)


LOCAL_NAME = "Local (Ollama on this Mac)"
LOCAL_URL = "http://127.0.0.1:11434/v1"
ALIAS = "cybertron-qwen3.8-27b-q4_k_m"


class FakeGrid(ThreadingHTTPServer):
    """The parts of the grid's API that the guide uses, with providers and programs a test sets up."""

    def __init__(self, providers=(), programs=()):
        super().__init__(("127.0.0.1", 0), GridHandler)
        self.providers = [dict({"base_url": "https://llm.example/v1", "is_default": False}, **p) for p in providers]
        self.programs = [dict({"provider_id": None, "model": None, "paused": False, "status": "idle"}, **p) for p in programs]
        self.models = {}          # provider id -> list
        self.failing = set()      # provider ids whose test fails
        self.no_tools = False
        self.old = False          # a server without model-test
        self.password = False
        self.answer = ("text", "OK")
        self.messages = []
        self.requests = []
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def port(self):
        return self.server_address[1]

    def count(self, method, path):
        return self.requests.count((method, path))

    def writes(self):
        return [r for r in self.requests if r[0] in ("PUT", "DELETE") or r[1].endswith("/messages") and r[0] == "POST"]

    def test_result(self, pid, model):
        if pid in self.failing:
            return {"ok": False, "tools_ok": False, "detail": "Cannot reach\nthe model endpoint"}
        if self.models.get(pid) and model not in self.models[pid]:
            return {"ok": False, "tools_ok": False, "detail": 'no such model "%s"' % model}
        return {"ok": True, "tools_ok": not self.no_tools, "detail": "pong", "latency_ms": 5}

    def close(self):
        self.shutdown()
        self.server_close()


class GridHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body, status=200):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_any(self):
        g = self.server
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        path = self.path.split("?")[0]
        g.requests.append((self.command, path))
        parts = path.strip("/").split("/")[1:]
        if parts == ["auth"]:
            return self.reply({"auth": "none"})
        if g.password:
            return self.reply({"error": "login"}, 401)
        kind, rows = parts[0], getattr(g, parts[0])
        if len(parts) == 1 and self.command == "GET":
            return self.reply({kind: rows})
        if len(parts) == 1:
            row = dict(body, id=max([x["id"] for x in rows] or [0]) + 1, is_default=not rows)
            rows.append(row)
            g.models.setdefault(row["id"], [row["model"]])
            return self.reply({"provider": row}, 201)
        row = next((x for x in rows if x["id"] == int(parts[1])), None)
        if row is None:
            return self.reply({"error": "No such program"}, 404)
        action = parts[2] if len(parts) > 2 else ""
        if action == "test":
            return self.reply(g.test_result(row["id"], row.get("model")))
        if action == "models":
            return self.reply({"models": g.models.get(row["id"], [])})
        if action == "model-test":
            if g.old:
                return self.reply({"error": "Not found"}, 404)
            provider = next((p for p in g.providers if p["id"] == row["provider_id"]), None) or \
                next(p for p in g.providers if p["is_default"])
            model = row["model"] or provider["model"]
            return self.reply(dict(g.test_result(provider["id"], model), model=model))
        if action == "messages":
            if self.command == "GET":
                return self.reply({"messages": g.messages})
            mid = len(g.messages) + 1
            g.messages.append({"id": mid, "role": "user", "kind": "text", "content": body["text"]})
            if g.answer:
                kind, text = g.answer
                g.messages.append({"id": mid + 1, "kind": kind, "content": text,
                                   "role": "assistant" if kind == "text" else "system"})
            return self.reply({"ok": True, "message": g.messages[mid - 1]})
        if self.command == "PUT":
            if body.get("is_default"):
                for other in rows:
                    other["is_default"] = False
            row.update(body)
        return self.reply({"program": row})

    do_GET = do_POST = do_PUT = do_DELETE = handle_any


class TestGridChecks(unittest.TestCase):
    """The register-provider.py subcommands that look at the default provider and the programs."""

    def grid(self, **kwargs):
        grid = FakeGrid(**kwargs)
        self.addCleanup(grid.close)
        return grid

    def run_script(self, grid, *args):
        proc = subprocess.run([sys.executable, "-", *args, "--port", str(grid.port)], input=REGISTER.read_text(),
                              capture_output=True, text=True, timeout=60)
        return proc.returncode, proc.stdout, proc.stderr

    def test_default_check_never_tests_needlessly(self):
        grid = self.grid(providers=[{"id": 1, "name": "Cloud", "model": "m", "is_default": True},
                                    {"id": 2, "name": "New", "model": "a"}])
        grid.models[1] = ["m"]
        rc, out, err = self.run_script(grid, "default-check", "--id", "2")
        self.assertEqual((rc, "STATE=working" in out, "DEFAULT_ID=1" in out), (0, True, True), out + err)
        self.assertEqual(grid.count("POST", "/api/providers/1/test"), 0)
        grid.models[1] = []             # no list: only then is it tested, and it passes
        self.assertIn("STATE=working", self.run_script(grid, "default-check", "--id", "2")[1])
        self.assertEqual(grid.count("POST", "/api/providers/1/test"), 1)
        grid.failing.add(1)
        self.assertIn("STATE=broken", self.run_script(grid, "default-check", "--id", "2")[1])
        self.assertIn("STATE=already", self.run_script(grid, "default-check", "--id", "1")[1])
        self.assertEqual(self.run_script(grid, "default-set", "--id", "2")[0], 0)
        self.assertEqual([p["is_default"] for p in grid.providers], [False, True])

    def test_programs_check_and_fix(self):
        grid = self.grid(
            providers=[{"id": 1, "name": "Bad", "model": "x"}, {"id": 2, "name": "New", "model": "a", "is_default": True},
                       {"id": 3, "name": "Gateway", "model": "g"}, {"id": 4, "name": "Unlisted", "model": "u"}],
            programs=[{"id": 1, "name": "On bad", "provider_id": 1}, {"id": 2, "name": "Default", "model": "test"},
                      {"id": 3, "name": "Latest", "provider_id": 2, "model": "a"},
                      {"id": 4, "name": "Fine", "provider_id": 3, "model": "g2"},
                      {"id": 5, "name": "No list", "provider_id": 4, "model": "whatever"}])
        grid.models.update({1: [], 2: ["a:latest"], 3: ["g", "g2"], 4: []})
        grid.failing.add(1)
        rc, out, err = self.run_script(grid, "programs-check", "--id", "2")
        self.assertEqual(rc, 0, err)
        lines = [l for l in out.splitlines() if l.startswith("PROGRAM=")]
        self.assertEqual(lines, [
            'PROGRAM=1\tOn bad\tits provider "Bad" does not work',
            'PROGRAM=2\tDefault\tits Model override is "test", which the provider "New" does not list'])
        self.assertEqual(grid.count("POST", "/api/providers/1/test"), 1)
        self.assertEqual(grid.count("POST", "/api/providers/2/test"), 0)
        self.run_script(grid, "programs-check", "--id", "2", "--broken", "1")
        self.assertEqual(grid.count("POST", "/api/providers/1/test"), 1, "a known verdict is not tested again")
        rc, out, err = self.run_script(grid, "programs-fix", "--id", "2", "--programs", "1,2")
        self.assertEqual((rc, out.count("FIXED=")), (0, 2), err)
        by_id = {p["id"]: (p["provider_id"], p["model"]) for p in grid.programs}
        self.assertEqual(by_id, {1: (2, None), 2: (None, None), 3: (2, "a"), 4: (3, "g2"), 5: (4, "whatever")})

    def test_names_from_the_grid_are_cleaned(self):
        grid = self.grid(providers=[{"id": 1, "name": "N\nSTATE=x\u202e", "model": "a", "is_default": True}],
                         programs=[{"id": 1, "name": "a\x1b[31m\tb\nPROGRAM=9\tz\tready"}])
        out = self.run_script(grid, "programs-using", "--id", "1")[1]
        self.assertEqual(out.splitlines(), ["TOTAL=1", "PROGRAM=1\ta [31m b PROGRAM=9 z ready\tready"])
        out = self.run_script(grid, "default-check", "--id", "1")[1]
        self.assertEqual(out.splitlines(), ["STATE=already", "DEFAULT_ID=1", "DEFAULT_NAME=N STATE=x", "PROVIDERS=1"])

    def test_program_test(self):
        grid = self.grid(providers=[{"id": 1, "name": "New", "model": "a", "is_default": True}],
                         programs=[{"id": 1, "name": "P"}, {"id": 2, "name": "Q", "model": "test"}])
        grid.models[1] = ["a"]
        rc, out, _ = self.run_script(grid, "program-test", "--id", "1")
        self.assertEqual((rc, "OK=1" in out, "MODEL=a" in out), (0, True, True), out)
        rc, out, _ = self.run_script(grid, "program-test", "--id", "2")
        self.assertEqual((rc, 'DETAIL=no such model "test"' in out), (1, True), out)
        self.assertEqual(self.run_script(grid, "program-test", "--id", "9")[0], 1)
        grid.old = True
        rc, out, _ = self.run_script(grid, "program-test", "--id", "1")
        self.assertEqual((rc, out.strip()), (4, "UNSUPPORTED=1"))

    def test_program_say(self):
        grid = self.grid(programs=[{"id": 1, "name": "P"}])
        self.assertEqual(self.run_script(grid, "program-say", "--id", "1")[1].splitlines(), ["RESULT=reply", "TEXT=OK"])
        self.assertEqual(grid.messages[0]["content"], "Reply with the single word OK.")
        grid.answer = ("error", "HTTP 404:\nmodel not found")
        self.assertEqual(self.run_script(grid, "program-say", "--id", "1")[1].splitlines(),
                         ["RESULT=error", "TEXT=HTTP 404: model not found"])
        grid.answer = None
        self.assertEqual(self.run_script(grid, "program-say", "--id", "1", "--wait", "1")[1].strip(), "RESULT=timeout")
        sent = len(grid.writes())
        for values, want in (({"status": "working"}, "busy"), ({"status": "waiting_user"}, "busy"),
                             ({"status": "offline", "paused": True}, "paused")):
            grid.programs[0].update(values)
            self.assertEqual(self.run_script(grid, "program-say", "--id", "1")[1].strip(), "RESULT=" + want)
        self.assertEqual(len(grid.writes()), sent, "a busy or paused program gets no message")

    def test_password_mode(self):
        grid = self.grid()
        grid.password = True
        for args in (("default-check",), ("programs-check",), ("programs-using",), ("program-say",)):
            self.assertEqual(self.run_script(grid, *args, "--id", "1")[0], 3)


GUIDE_LIMACTL = """\
    #!/bin/bash
    # The shared stub, except that Python for the VM runs here (against the fake grid).
    args=("$@")
    while [ $# -gt 0 ]; do
        if [ "$1" = python3 ]; then
            shift
            printf 'provider %s\\n' "$*" >> "$STUB_LOG"
            exec "$STUB_PYTHON" "$@"
        fi
        shift
    done
    exec "$(dirname "$0")/limactl-stub" "${args[@]}"
"""


@unittest.skipUnless(sys.platform == "darwin", "plutil is macOS only")
class TestGuide(unittest.TestCase):
    """The whole guide on a pretended 64 GB Apple silicon Mac, with a fake Ollama and a fake grid."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        write_exe(self.bin / "limactl-stub", STUB_LIMACTL)
        write_exe(self.bin / "limactl", textwrap.dedent(GUIDE_LIMACTL))
        write_exe(self.bin / "ssh", "#!/bin/bash\nexit 0\n")
        write_exe(self.bin / "uname", "#!/bin/bash\necho arm64\n")
        write_exe(self.bin / "sysctl", '#!/bin/bash\n[ "$2" = hw.ncpu ] && echo 12 || echo "${STUB_RAM:-68719476736}"\n')
        self.ollama_dir = self.tmp / "ollama-bin"
        self.ollama_dir.mkdir()
        write_exe(self.ollama_dir / "ollama", '#!/bin/bash\necho "ollama $*" >> "$STUB_LOG"\n'
                  'if [ "$1" = list ]; then echo NAME; echo "$STUB_TAG"; fi\n'
                  'if [ "$1" = create ]; then cat "$4" >> "$STUB_LOG"; fi\n')
        self.log = self.tmp / "calls.log"
        self.ct = self.tmp / "ct"
        inst = self.ct / "lima" / "cybertron"
        inst.mkdir(parents=True)
        (self.ct / "logs").mkdir()
        (inst / "lima.yaml").write_text("# stub\n")
        (inst / "ssh.config").write_text("# stub\n")
        self.api = ThreadingHTTPServer(("127.0.0.1", 0), FakeOllama)
        self.api.tags = {"cybertron-qwen3-30b:latest": 19 * 10**9, "qwen3.8:27b-q8_0": 30 * 10**9,
                         "qwen3.8:27b-q4_K_M": 17 * 10**9}
        threading.Thread(target=self.api.serve_forever, daemon=True).start()
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)

    def grid(self, **kwargs):
        grid = FakeGrid(**kwargs)
        self.addCleanup(grid.close)
        (self.ct / "config").write_text("PORT=%d\nLIMACTL=%s\nINSTALLED_AT=x\n" % (grid.port, self.bin / "limactl"))
        return grid

    def env(self, **extra):
        env = {
            "HOME": str(self.tmp), "PATH": "%s:/usr/bin:/bin:/usr/sbin:/sbin" % self.bin, "CYBERTRON_HOME": str(self.ct),
            "CYBERTRON_SECURITY": "/usr/bin/false",
            "STUB_LOG": str(self.log), "STUB_STATE": "Running", "STUB_PYTHON": sys.executable, "CYBERTRON_NO_OPEN": "1",
            "CYBERTRON_LIMA_FALLBACKS": "", "CYBERTRON_NO_HELPER": "1", "STUB_CURL": '{"version":"0.9.1"}', "STUB_TAG": "qwen3.8:27b-q4_K_M",
            "STUB_SS": 'LISTEN 0 128 127.0.0.1:11434 0.0.0.0:* users:(("sshd",pid=900,fd=9))',
            "CYBERTRON_OLLAMA_URL": "http://127.0.0.1:%d" % self.api.server_address[1],
            "CYBERTRON_OLLAMA_FALLBACKS": str(self.ollama_dir / "ollama"),
        }
        env.update(extra)
        return env

    def run_guide(self, *args, **extra):
        proc = subprocess.run([SYSTEM_BASH, str(CLI), "local-llm", *args], env=self.env(**extra), capture_output=True,
                              text=True, stdin=subprocess.DEVNULL, timeout=120)
        return proc.returncode, proc.stdout + proc.stderr

    def talk(self, command, answers, **extra):
        """Run with a terminal on stdin; ``answers`` are typed one by one, as the questions come."""
        master, slave = pty.openpty()
        # no echo: macOS holds a process at its exit until someone has read the echoed input
        mode = termios.tcgetattr(slave)
        mode[3] &= ~termios.ECHO
        termios.tcsetattr(slave, termios.TCSANOW, mode)
        out = self.tmp / "talk.log"
        with open(out, "wb") as sink:
            proc = subprocess.Popen([SYSTEM_BASH] + command, env=self.env(**extra), stdin=slave, stdout=sink,
                                    stderr=subprocess.STDOUT, start_new_session=True)
        os.close(slave)
        try:
            for index, answer in enumerate(answers, 1):
                end = time.monotonic() + 60
                while len(re.findall(r"\[(?:Y/n|y/N|1-\d, Enter = \d)\] ", out.read_text())) < index:
                    self.assertLess(time.monotonic(), end, "no question %d: %s" % (index, out.read_text()))
                    self.assertIsNone(proc.poll(), "ended before question %d: %s" % (index, out.read_text()))
                    time.sleep(0.05)
                os.write(master, (answer + "\n").encode())
            proc.wait(60)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            os.close(master)
        return proc.returncode, out.read_text()

    def test_dry_run_prefers_the_downloaded_model(self):
        self.grid()
        rc, out = self.run_guide("--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn("qwen3.8:27b  already downloaded (as qwen3.8:27b-q4_K_M)", out)
        self.assertEqual(out.count("already downloaded (as"), 1)
        self.assertIn("Chosen: qwen3.8:27b-q4_K_M (your download of qwen3.8:27b) with a context window of 32768", out)
        self.assertNotIn("ollama pull", out)
        self.assertFalse((self.ct / "local-llm").exists())

    def test_without_a_download_model_1_stays_the_default(self):
        self.grid()
        self.api.tags = {"qwen3.8:27b-q8_0": 30 * 10**9}
        out = self.run_guide("--dry-run")[1]
        self.assertNotIn("already downloaded (as", out)
        self.assertIn("Chosen: qwen3:30b with", out)

    def test_a_build_without_tools_is_never_the_default(self):
        self.grid()
        self.api.tags = {"qwen3.8:27b-text-q4_K_M": 18 * 10**9}
        out = self.run_guide("--dry-run")[1]
        self.assertNotIn("already downloaded (as", out)
        self.assertIn("Chosen: qwen3:30b with", out)
        self.api.tags["qwen3.8:27b-q4_K_M"] = 17 * 10**9            # further from the table's size, but usable
        self.assertIn("Chosen: qwen3.8:27b-q4_K_M (", self.run_guide("--dry-run")[1])

    def remember(self, **values):
        (self.ct / "local-llm").write_text("".join("%s=%s\n" % item for item in values.items()))

    def test_a_second_run_keeps_the_model_that_is_set_up(self):
        self.api.tags["qwen3:8b"] = 5 * 10**9                       # not in this Mac's class
        for run in ("enter", "--yes", "--dry-run"):
            grid = self.scenario()
            self.remember(MODEL="qwen3:8b", CONTEXT=20000, MAX_OUTPUT=3000, EST_MEMORY_GB=8)
            if run == "enter":
                rc, out = self.talk([str(CLI), "local-llm"], ["", "y", "y", "n"], STUB_TAG="qwen3:8b")
                self.assertIn("[1-4, Enter = 4]", out)
                self.assertIsNone(grid.programs[0]["model"])        # the repair the user came for
            else:
                rc, out = self.run_guide(run, STUB_TAG="qwen3:8b")
            self.assertEqual(rc, 0, out)
            self.assertIn("4) qwen3:8b  the one set up now", out)
            self.assertIn("Chosen: qwen3:8b with a context window of 20000", out)
            self.assertNotIn("ollama pull", out)
            if run != "--dry-run":
                self.assertEqual((grid.providers[1]["model"], grid.providers[1]["context_tokens"],
                                  grid.providers[1]["max_output_tokens"]), ("cybertron-qwen3-8b", 20000, 3000))

    def test_a_remembered_model_of_the_class_is_marked_in_place(self):
        self.grid()
        self.api.tags["qwen3:30b"] = 19 * 10**9
        self.remember(MODEL="qwen3.8:27b-q4_K_M", CONTEXT=16384)
        out = self.run_guide("--dry-run")[1]
        self.assertIn("2) qwen3.8:27b  the one set up now (as qwen3.8:27b-q4_K_M)", out)
        self.assertNotIn("4) ", out)
        self.assertIn("Chosen: qwen3.8:27b-q4_K_M (your download of qwen3.8:27b) with a context window of 16384", out)
        self.assertIn("context window of 8192", self.run_guide("--dry-run", "--context", "8192")[1])
        # --model starts over with the table's values
        self.assertIn("context window of 32768", self.run_guide("--dry-run", "--model", "qwen3.8:27b-q4_K_M")[1])

    def test_a_remembered_model_that_is_gone_or_not_in_the_table(self):
        self.grid()
        self.remember(MODEL="gone:1b", CONTEXT=16384)
        self.assertIn("Chosen: qwen3.8:27b-q4_K_M", self.run_guide("--dry-run")[1])
        self.api.tags["mine:latest"] = 10**9
        self.remember(MODEL="mine", CONTEXT=16384)
        self.assertIn("Chosen: mine with a context window of 16384", self.run_guide("--dry-run")[1])
        out = self.run_guide("--dry-run", STUB_RAM=str(8 * 2**30))[1]       # no class fits this Mac
        self.assertIn("No model fits", out)
        self.assertIn("1) mine  the one set up now", out)

    def test_dry_run_never_wakes_ollama(self):
        self.grid()
        write_exe(self.bin / "open", '#!/bin/bash\necho "open $*" >> "$STUB_LOG"\n')
        script = ('source "%s"; ollama_wake() { echo WOKEN >> "$STUB_LOG"; return 1; }; cmd_local_llm %s')
        for args, woken in (("--dry-run", False), ("--yes", True)):
            proc = subprocess.run([SYSTEM_BASH, "-c", script % (CLI, args)], capture_output=True, text=True, timeout=60,
                                  env=self.env(CYBERTRON_OLLAMA_URL="http://127.0.0.1:9"), stdin=subprocess.DEVNULL)
            self.assertEqual("WOKEN" in self.log.read_text(), woken, proc.stdout + proc.stderr)

    def test_named_long_tag_gets_the_table_values(self):
        grid = self.grid()
        rc, out = self.run_guide("--model", "qwen3.8:27b-q4_K_M", "--yes")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("not in the model table", out)
        self.assertIn("FROM qwen3.8:27b-q4_K_M\nPARAMETER num_ctx 32768\n", self.log.read_text())
        p = grid.providers[0]
        self.assertEqual((p["model"], p["context_tokens"], p["vision"]), (ALIAS, 32768, True))
        state = (self.ct / "local-llm").read_text()
        self.assertIn("MODEL=qwen3.8:27b-q4_K_M\n", state)
        self.assertIn("EST_MEMORY_GB=29\n", state)
        self.assertIn("is the only provider, so it is the default", out)
        self.assertIn("There are no programs yet", out)
        rc, out = self.run_guide("--model", "qwen3.8:27b-q8_0", "--dry-run", STUB_TAG="qwen3.8:27b-q8_0")
        self.assertIn("not in the model table", out)

    def scenario(self):
        grid = self.grid(
            providers=[{"id": 1, "name": "Local", "base_url": "http://host:11434/v1", "model": "llama3.1", "is_default": True}],
            programs=[{"id": 1, "name": "Scout", "model": "test"}, {"id": 2, "name": "Pinned", "provider_id": 1},
                      {"id": 3, "name": "Resting", "paused": True}])
        grid.models[1] = []
        grid.failing.add(1)
        return grid

    def test_broken_default_and_programs_are_repaired_after_a_yes(self):
        grid = self.scenario()
        rc, out = self.talk([str(CLI), "local-llm"], ["", "y", "y", "y"])
        self.assertEqual(rc, 0, out)
        self.assertIn("[1-3, Enter = 2]", out)
        self.assertIn("the default 'Local' does not work", out)
        self.assertIn("'%s' is now the default" % LOCAL_NAME, out)
        self.assertIn('Scout: its Model override is "test"', out)
        self.assertIn('Pinned: its provider "Local" does not work', out)
        self.assertNotIn("Resting: its", out)
        self.assertEqual([(p["provider_id"], p["model"]) for p in grid.programs], [(None, None), (2, None), (None, None)])
        self.assertEqual(grid.count("POST", "/api/providers/1/test"), 1)
        for name in ("Scout", "Pinned", "Resting"):
            self.assertIn("PASS  %s (reply and tool call, %s)" % (name, ALIAS), out)
        self.assertIn("PASS  Scout answered: OK", out)
        self.assertEqual(grid.count("POST", "/api/programs/1/messages"), 1)
        self.assertIn("Local model ready", out)

    def test_yes_changes_no_program_and_sends_nothing(self):
        grid = self.scenario()
        rc, out = self.run_guide("--yes")
        self.assertEqual(rc, 0, out)
        self.assertIn("is now the default", out)            # the old one was broken
        self.assertIn("No program was changed", out)
        self.assertFalse([w for w in grid.writes() if w[1].startswith("/api/programs")])
        self.assertIn('FAIL  Scout - no such model "test"', out)

    def test_a_working_default_is_kept(self):
        for answers in (None, ["", "y", "n"]):
            grid = self.grid(providers=[{"id": 1, "name": "Cloud", "model": "m", "is_default": True}],
                             programs=[{"id": 1, "name": "Scout"}])
            grid.models[1] = ["m"]
            (self.ct / "local-llm").unlink(missing_ok=True)
            rc, out = self.talk([str(CLI), "local-llm"], answers) if answers else self.run_guide("--yes")
            self.assertEqual(rc, 0, out)
            self.assertIn("the default stays 'Cloud'", out)
            self.assertIn("No program uses '%s' yet" % LOCAL_NAME, out)
            self.assertTrue(grid.providers[0]["is_default"])
            self.assertEqual(grid.count("POST", "/api/providers/1/test"), 0)
            self.assertEqual(grid.writes(), [])

    def test_a_provider_set_to_a_model_it_lacks_is_named(self):
        # Same Ollama: its list is complete, so the program is offered. A gateway may know more than it lists.
        for url, certain in (("http://localhost:11434/v1", True), ("https://llm.example/v1", False)):
            grid = self.grid(providers=[{"id": 1, "name": "Mine", "base_url": url, "model": "llama3.1", "is_default": True}],
                             programs=[{"id": 1, "name": "Scout"}])
            grid.models[1] = ["qwen3.8:27b-q4_K_M"]
            (self.ct / "local-llm").unlink(missing_ok=True)
            rc, out = self.run_guide("--yes")
            self.assertEqual(rc, 0, out)
            self.assertIn("the default 'Mine' is set to \"llama3.1\", which it does not list", out)
            self.assertIn('Scout: its provider "Mine" is set to "llama3.1", which it does not list', out)
            self.assertNotIn("no program needs a change", out)
            self.assertEqual("No program was changed" in out, certain, out)
            self.assertEqual(grid.count("POST", "/api/providers/1/test"), 0)
            self.assertEqual(grid.writes(), [])

    def test_an_older_server_does_not_break_the_guide(self):
        grid = self.grid(programs=[{"id": 1, "name": "Scout"}, {"id": 2, "name": "Two"}])
        grid.old = True
        rc, out = self.run_guide("--yes")
        self.assertEqual(rc, 0, out)
        self.assertEqual(out.count("cannot test a program's model yet"), 1)
        self.assertIn("Local model ready", out)

    def test_a_failed_provider_test_changes_nothing_else(self):
        for failing, no_tools, code in (({2}, False, 1), (set(), True, 0)):
            grid = self.scenario()
            grid.failing |= failing
            grid.no_tools = no_tools
            (self.ct / "local-llm").unlink(missing_ok=True)
            rc, out = self.run_guide("--yes")
            self.assertEqual(rc, code, out)
            self.assertIn("not checked or changed", out)
            self.assertNotIn("Local model ready", out)
            self.assertEqual(grid.writes(), [])
            self.assertEqual(grid.count("GET", "/api/programs"), 0)

    def test_password_login_ends_cleanly(self):
        grid = self.grid()
        grid.password = True
        rc, out = self.run_guide("--yes")
        self.assertEqual(rc, 0, out)
        self.assertIn("The grid has a password login", out)
        self.assertIn(LOCAL_URL, out)
        self.assertNotIn("default provider", out)

    def offer(self, answers=None, prefix="", **extra):
        self.grid()
        command = ["-c", 'source "%s"; cmd_local_llm() { echo "GUIDE yes=$OPT_YES"; exit 1; }; LIMACTL="%s"; %s llm_offer; echo "rc=$?"'
                   % (CLI, self.bin / "limactl", prefix)]
        if answers is not None:
            return self.talk(command, answers, **extra)[1]
        return subprocess.run([SYSTEM_BASH] + command, env=self.env(**extra), capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=60).stdout

    def test_install_offers_the_guide(self):
        out = self.offer([""])
        self.assertIn("Set up a local model on this Mac now? [Y/n] ", out)
        self.assertIn("GUIDE yes=0", out)
        self.assertIn("the local model was not set up", out)
        self.assertIn("rc=0", out)                      # a failed guide never fails the install
        out = self.offer(["n"])
        self.assertNotIn("GUIDE", out)
        self.assertRegex(out, r"local-llm\nrc=0")

    def test_install_only_hints_without_a_terminal_or_with_yes(self):
        for out in (self.offer(), self.offer([], prefix="OPT_YES=1;")):
            self.assertNotIn("[Y/n]", out)
            self.assertIn("local-llm\nrc=0", out)
            self.assertNotIn("--dry-run", out)
        self.assertEqual(self.offer([], STUB_RAM=str(16 * 2**30)).strip(), "rc=0")      # below the floor

    def test_install_flags(self):
        body = function_body(cli_text(), "cmd_install")
        self.assertIn('elif [ "$opt_llm" != --no-local-llm ]; then\n        llm_offer', body)
        proc = subprocess.run([SYSTEM_BASH, str(CLI), "install", "--local-llm", "--no-local-llm"], env=self.env(),
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 2, proc.stderr)


if __name__ == "__main__":
    unittest.main()
