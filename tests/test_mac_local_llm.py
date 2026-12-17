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
import re
import shutil
import subprocess
import sys
import tempfile
import threading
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
        self.assertEqual(len(re.findall(r"-R ", self.code)), 3)    # forward, cancel on squatter, unlink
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
        self._json({"version": "0.0.1-test"} if self.path == "/api/version" else {})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        caps = ["completion", "tools"] if body.get("model") != "notools:1b" else ["completion"]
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
            "CYBERTRON_LIMA_FALLBACKS": "", "CYBERTRON_OLLAMA_URL": api,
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
               "CYBERTRON_LIMA_FALLBACKS": "", "CYBERTRON_OLLAMA_URL": "http://127.0.0.1:9",
               "CYBERTRON_OLLAMA_FALLBACKS": ""}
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
        self.assertEqual(imports, {"argparse", "json", "sys", "urllib"})
        self.assertIn("ProxyHandler({})", text)
        self.assertIn('"X-Cybertron", "1"', text)


if __name__ == "__main__":
    unittest.main()
