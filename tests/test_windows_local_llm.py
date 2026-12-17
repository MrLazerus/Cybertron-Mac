"""The guided local-LLM set-up for Windows (windows/Setup-LocalLLM.ps1).

The PowerShell logic itself is covered by windows/tests/Test-CybertronScripts.ps1 (run on
Windows); here: the model table (windows/local-llm-models.json) and static guarantees about the
scripts that hold on every platform.
"""
import datetime
import json
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
WINDOWS = REPO / "windows"
TABLE = WINDOWS / "local-llm-models.json"
HOST_NAME = "windows-host.cybertron.internal"
TAG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*:[a-z0-9][A-Za-z0-9._-]*$")
OVERHEAD_GB = 1.0
# f16 K+V bytes per token = 2 * layers * kv_heads * head_dim * 2 (published configs; gpt-oss counted
# as if every layer kept the full context, although half of them use a 128-token window)
KV_BYTES_PER_TOKEN = {
    "qwen3:4b": 2 * 36 * 8 * 128 * 2,       # head_dim 128 (set explicitly, not hidden/heads = 80)
    "qwen3:8b": 2 * 36 * 8 * 128 * 2,
    "qwen3:14b": 2 * 40 * 8 * 128 * 2,
    "qwen3:30b": 2 * 48 * 4 * 128 * 2,
    "llama3.2:3b": 2 * 28 * 8 * 128 * 2,
    "llama3.1:8b": 2 * 32 * 8 * 128 * 2,
    "mistral-small3.2:24b": 2 * 40 * 8 * 128 * 2,
    "gpt-oss:20b": 2 * 24 * 8 * 64 * 2,
}


def read(name):
    return (WINDOWS / name).read_text(encoding="ascii")      # 5.1 reads BOM-less files as ANSI


def strip_comments(text):
    text = re.sub(r"<#.*?#>", "", text, flags=re.S)
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def code_only(text):
    """Drop comments, here-strings and string literals (roughly) for syntax heuristics."""
    text = re.sub(r"<#.*?#>", "", text, flags=re.S)
    text = re.sub(r"@'\n.*?\n'@", "''", text, flags=re.S)
    text = re.sub(r"'[^'\n]*'", "''", text)
    text = re.sub(r'"[^"\n]*"', '""', text)
    return "\n".join(line.split("#", 1)[0] for line in text.splitlines())


def function_body(text, name):
    match = re.search(r"^function %s\b.*?^}" % re.escape(name), text, re.S | re.M)
    assert match, name
    return match.group(0)


class TestModelTable(unittest.TestCase):
    def setUp(self):
        raw = TABLE.read_bytes()
        self.assertTrue(all(b < 128 for b in raw), "the table is read by Windows PowerShell 5.1: ASCII only")
        self.table = json.loads(raw.decode("ascii"))
        self.tiers = self.table["tiers"]

    def models(self):
        for tier in self.tiers:
            for model in tier["models"]:
                yield tier, model

    def test_header(self):
        self.assertEqual(self.table["schema"], 1)
        checked = datetime.date.fromisoformat(self.table["checked"])       # the date the tags were verified
        self.assertGreaterEqual(checked, datetime.date(2026, 12, 1))
        self.assertLessEqual(checked, datetime.date.today() + datetime.timedelta(days=1))
        self.assertIn("ollama.com/library", self.table["source"])
        self.assertEqual(self.table["ollama"]["winget_id"], "Ollama.Ollama")
        self.assertTrue(self.table["ollama"]["download_url"].startswith("https://ollama.com/"))
        self.assertEqual(self.table["ollama"]["port"], 11434)
        self.assertTrue(0.5 <= self.table["desktop_reserve_gb"] <= 2)
        for key in ("memory_model", "how_to_update"):
            self.assertGreater(len(self.table[key]), 40)

    def test_tiers_are_ordered_and_start_with_cpu(self):
        ids = [tier["id"] for tier in self.tiers]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(ids[0], "cpu")
        minimums = [tier["min_usable_gpu_gb"] for tier in self.tiers]
        self.assertEqual(minimums[0], 0)
        self.assertEqual(minimums, sorted(minimums))
        self.assertEqual(len(minimums), len(set(minimums)), "two tiers with the same threshold")
        self.assertGreaterEqual(self.tiers[0]["min_ram_gb"], 8)
        for tier in self.tiers:
            for key in ("label", "summary"):
                self.assertGreater(len(tier[key]), 10, tier["id"])
            self.assertIsInstance(tier["below_floor"], bool)
            self.assertTrue(1 <= len(tier["models"]) <= 3, tier["id"])
            tags = [model["tag"] for model in tier["models"]]
            self.assertEqual(len(tags), len(set(tags)), tier["id"])
        # common cards land in a tier of their own: 6, 8, 12, 16, 24, 32 GB minus the desktop reserve
        reserve = self.table["desktop_reserve_gb"]
        for card in (6, 8, 12, 16, 24, 32):
            self.assertIn(card - reserve, minimums, card)

    def test_floor(self):
        floor = self.table["floor"]
        self.assertGreaterEqual(floor["min_usable_gpu_gb"], 5)
        for word in ("too slow", "unreliable", "cloud", "company"):
            self.assertIn(word, floor["message"])
        # below the floor exactly the tiers under it, and they come first
        flags = [tier["below_floor"] for tier in self.tiers]
        self.assertEqual(flags, sorted(flags, reverse=True))
        self.assertTrue(flags[0])
        self.assertFalse(flags[-1])
        for tier in self.tiers:
            self.assertEqual(tier["below_floor"], tier["min_usable_gpu_gb"] < floor["min_usable_gpu_gb"], tier["id"])

    def test_every_model_calls_tools(self):
        for tier, model in self.models():
            self.assertIs(model["tools"], True, "%s in %s" % (model["tag"], tier["id"]))
            self.assertIsInstance(model["vision"], bool)
        self.assertTrue(any(model["vision"] for _, model in self.models()), "no vision model at all")

    def test_tags_and_sources(self):
        for _, model in self.models():
            tag = model["tag"]
            self.assertRegex(tag, TAG_RE)
            self.assertFalse(tag.endswith(":latest"), tag)          # a moving target cannot be verified
            self.assertNotIn("cloud", tag)                          # local models only
            self.assertEqual(model["library_url"], "https://ollama.com/library/" + tag.split(":")[0])
            self.assertGreater(len(model["note"]), 30, tag)

    def test_sizes_are_sane(self):
        for tier, model in self.models():
            tag = "%s in %s" % (model["tag"], tier["id"])
            self.assertTrue(0.3 <= model["download_gb"] <= 60, tag)
            self.assertTrue(8192 <= model["context_tokens"] <= 262144, tag)
            self.assertLessEqual(model["context_tokens"], model["max_context_tokens"], tag)
            self.assertTrue(1024 <= model["max_output_tokens"] <= model["context_tokens"] // 2, tag)
            # memory is budgeted for the context too, not just for the weights:
            # at least 0.04 GB per 1000 tokens on top of weights + 1 GB (GPU runtime + compute graph)
            floor = model["download_gb"] + OVERHEAD_GB + 0.04 * model["context_tokens"] / 1000
            self.assertGreaterEqual(model["est_memory_gb"], round(floor, 1) - 0.05, tag)
            # where the architecture is known, the f16 attention cache is computed exactly
            if model["tag"] in KV_BYTES_PER_TOKEN:
                exact = model["download_gb"] + OVERHEAD_GB + KV_BYTES_PER_TOKEN[model["tag"]] * model["context_tokens"] / 1e9
                self.assertGreaterEqual(model["est_memory_gb"], exact - 0.05, tag)
            # ... but not absurdly: at most the pessimistic 0.4 GB per 1000 tokens, plus half a GB
            self.assertLessEqual(model["est_memory_gb"],
                                 model["download_gb"] + OVERHEAD_GB + 0.4 * model["context_tokens"] / 1000 + 0.5, tag)
            if tier["min_usable_gpu_gb"] > 0:
                # ... and the whole of it fits the smallest card of the tier
                self.assertLessEqual(model["est_memory_gb"], tier["min_usable_gpu_gb"], tag)
            else:
                self.assertLessEqual(model["est_memory_gb"], tier["min_ram_gb"] / 2, tag)

    def test_the_same_tag_has_the_same_facts_everywhere(self):
        facts = {}
        for _, model in self.models():
            seen = facts.setdefault(model["tag"], model)
            for key in ("download_gb", "max_context_tokens", "tools", "vision", "library_url"):
                self.assertEqual(seen[key], model[key], "%s: %s" % (model["tag"], key))

    def test_bigger_cards_never_get_less_context_for_the_first_choice(self):
        gpu = [tier for tier in self.tiers if tier["min_usable_gpu_gb"] > 0 and not tier["below_floor"]]
        self.assertGreaterEqual(gpu[-1]["models"][0]["context_tokens"], gpu[0]["models"][0]["context_tokens"])
        self.assertGreaterEqual(gpu[-1]["models"][0]["download_gb"], gpu[0]["models"][0]["download_gb"])


class TestSharedInvariants(unittest.TestCase):
    """The checks this table shares with mac/local-llm-models.json (tests/local_llm_table_checks.py)."""

    def test_shared(self):
        from local_llm_table_checks import check_common, load
        check_common(self, load(TABLE), ram_tier_key="min_ram_gb")


class TestSetupScriptStatic(unittest.TestCase):
    NAME = "Setup-LocalLLM.ps1"

    def setUp(self):
        self.text = read(self.NAME)
        self.code = strip_comments(self.text)

    def test_ascii_lf_and_balanced(self):
        data = (WINDOWS / self.NAME).read_bytes()
        self.assertTrue(all(b < 128 for b in data))
        self.assertNotIn(b"\t", data)
        code = code_only(self.text)
        for opener, closer in ("{}", "()", "[]"):
            self.assertEqual(code.count(opener), code.count(closer), "unbalanced %s%s" % (opener, closer))
        # the quote heuristics above only hold while no code line has an odd number of quotes
        for line in self.code.splitlines():
            if "#" in line:
                continue
            self.assertEqual(line.count('"') % 2, 0, line)
            self.assertEqual(line.count("'") % 2, 0, line)

    def test_no_powershell_7_only_syntax(self):
        code = code_only(self.text)
        self.assertNotIn("??", code)
        self.assertNotIn("?.", code)
        self.assertNotRegex(code, r"\s&&\s")
        self.assertNotRegex(code, r"\s\|\|\s")
        self.assertNotRegex(code, r"\?\s[^:\n]+\s:\s")  # ternary
        self.assertNotIn("-Parallel", code)
        for word in ("ConvertFrom-Json -AsHashtable", "-SkipCertificateCheck", "Join-String", "$IsWindows", "pwsh"):
            self.assertNotIn(word, self.text)

    def test_parameters_and_conventions(self):
        for needle in ("[CmdletBinding()]", "Set-StrictMode -Version 2.0", "$ErrorActionPreference = 'Stop'",
                       "$env:WSL_UTF8 = '1'", "[switch]$DryRun", "[string]$Model = ''", "[switch]$Yes",
                       "[switch]$Remove", "[switch]$NoElevate", "[int]$ContextTokens = 0",
                       "[ValidateSet('none', 'add', 'remove')]", "[string]$FirewallStep = 'none'",
                       "if ($MyInvocation.InvocationName -eq '.') { return }",
                       "Replace([string][char]0, '')", "exit $exitCode"):
            self.assertIn(needle, self.text, needle)
        # same helpers as the installer, so the two read alike
        installer = read("Install-Cybertron.ps1")
        for name in ("Test-IsAdmin", "Invoke-Captured", "Format-Argument", "Invoke-Streamed", "Get-Field"):
            self.assertIn("function " + name, self.text)
            self.assertIn("function " + name, installer)
        self.assertLess(self.text.index("$env:WSL_UTF8 = '1'"), self.text.index("'wsl.exe'"))

    def test_forbidden_constructs(self):
        lowered = self.code.lower()
        for word in ("invoke-expression", "iex ", "invoke-webrequest", "invoke-restmethod", "downloadstring",
                     "downloadfile", "start-bitstransfer", "set-executionpolicy", "wslpath", "/mnt/",
                     "-asplaintext", "get-credential", "netsh ", "portproxy", "set-netfirewallprofile",
                     "disable-netfirewallrule", "defaultinboundaction", "set-content", "add-content", "out-file"):
            self.assertNotIn(word, lowered, word)
        # files written: the state file and a temporary Modelfile, nothing else (.wslconfig is only read)
        self.assertEqual(self.code.count("WriteAllText("), 2)
        # nothing is ever uninstalled or deleted in Ollama: the user is told how
        self.assertNotRegex(self.code, r"@\(\s*'(rm|delete|uninstall)'")
        self.assertNotIn("'uninstall'", lowered)
        self.assertNotIn("/api/delete", lowered)
        remove = function_body(self.text, "Invoke-Remove")
        for needle in ("NOT removed", "ollama rm ", "ollama list", "Settings > Apps"):
            self.assertIn(needle, remove)
        # no password is asked for or sent
        self.assertNotIn("/api/login", self.code)
        self.assertNotIn("AsSecureString", self.code)
        self.assertNotIn("api_key", self.code)
        # winget: the id comes from the table, the command is shown, terms are not accepted for the user
        self.assertNotIn("--accept-package-agreements", self.text)
        self.assertNotIn("--accept-source-agreements", self.text)
        install = function_body(self.text, "Install-Ollama")
        self.assertLess(install.index("Write-Host ('       winget '"), install.index("Confirm-Step"))
        self.assertLess(install.index("Confirm-Step"), install.index("Invoke-Streamed 'winget.exe'"))
        self.assertIn("Stop-Clean", install[:install.index("Get-WingetCommand")])      # no winget: stop cleanly
        self.assertIn("$download", install[:install.index("Get-WingetCommand")])

    def test_recommendations_come_from_the_table(self):
        self.assertIn("$ModelTablePath = Join-Path $PSScriptRoot 'local-llm-models.json'", self.text)
        table = json.loads(TABLE.read_text(encoding="ascii"))
        for tier in table["tiers"]:
            for model in tier["models"]:
                self.assertNotIn(model["tag"], self.code, "model tags belong in the table, not in the script")
        select = function_body(self.text, "Select-Model")
        for needle in ("below_floor", "$Table.floor", "Confirm-Step '   Set a local model up anyway?' $false"):
            self.assertIn(needle, select)

    def test_hardware_detection(self):
        for needle in ("nvidia-smi.exe", "--query-gpu=name,memory.total", "HardwareInformation.qwMemorySize",
                       "{4d36e968-e325-11ce-bfc1-08002be10318}", "Win32_ComputerSystem", "AvailableFreeSpace",
                       "OLLAMA_MODELS", "Basic (Display|Render)|Remote Display"):
            self.assertIn(needle, self.text, needle)
        self.assertNotIn("AdapterRAM", self.code)       # capped at 4 GB
        best = function_body(self.text, "Select-BestGpu")
        self.assertIn("if ($gpu.kind -ne 'discrete') { continue }", best)

    def test_dry_run_changes_nothing(self):
        main = function_body(self.text, "Invoke-Main")
        dry = main.index("Invoke-DryRun $table $selection $config")
        self.assertLess(dry, main.index("return", dry))
        for later in ("Read-State", "Initialize-Ollama", "Install-Model", "Save-State", "Enable-Access",
                      "Connect-Provider", "Start-Grid"):
            self.assertLess(main.index("return", dry), main.index(later), later)
        changing = ("Invoke-Streamed", "SetEnvironmentVariable", "Invoke-Elevated", "Invoke-GridApi", "Save-State",
                    "Set-DistroHostName", "Invoke-WslCaptured", "Start-OllamaApp", "Stop-OllamaApp", "Start-Grid",
                    "Start-Process", "Confirm-Step", "Read-Host", "New-NetFirewallRule", "Invoke-Captured")
        for name in ("Invoke-DryRun", "Select-Model", "Get-Hardware", "Write-Hardware", "Read-ModelTable",
                     "Read-WslConfigMode", "Get-RegistryGpus"):
            body = function_body(self.text, name)
            if name == "Select-Model":      # its questions are skipped in a dry run
                self.assertIn("elseif ($DryRun -or $Yes) {", body)
                body = body[:body.index("elseif ($DryRun -or $Yes) {")]
            for word in changing:
                self.assertNotIn(word, body, "%s: %s" % (name, word))

    def test_every_change_is_asked_for(self):
        self.assertIn("if ($Yes) { return $true }", function_body(self.text, "Confirm-Step"))
        self.assertIn("catch { return $false }", function_body(self.text, "Confirm-Step"))     # no console: no
        model = function_body(self.text, "Install-Model")
        self.assertLess(model.index("diskFreeGb -lt ($size + 2)"), model.index("@('pull'"))      # disk first
        self.assertLess(model.index("Confirm-Step '   Download it now?'"), model.index("@('pull'"))
        self.assertIn("Invoke-Streamed $OllamaExe @('pull'", model)                              # visible progress
        self.assertIn("PARAMETER num_ctx", model)
        nat = function_body(self.text, "Enable-NatAccess")
        self.assertLess(nat.index("Confirm-Step '   Set OLLAMA_HOST and restart Ollama now"),
                        nat.index("[Environment]::SetEnvironmentVariable('OLLAMA_HOST'"))
        elevated = function_body(self.text, "Invoke-Elevated")
        self.assertLess(elevated.index("Confirm-Step"), elevated.index("-Verb RunAs"))
        self.assertIn("if ($NoElevate) { Stop-Clean $manual }", elevated)

    def test_ollama_is_never_opened_before_the_firewall_is_closed(self):
        nat = function_body(self.text, "Enable-NatAccess")
        firewall = nat.index("Invoke-Elevated $arguments $why")
        verified = nat.index("'The firewall rules were not created")
        bind = nat.index("[Environment]::SetEnvironmentVariable('OLLAMA_HOST'")
        self.assertLess(firewall, verified)
        self.assertLess(verified, bind)
        self.assertLess(bind, nat.index("Stop-OllamaApp"))
        # the adapter the rule is made for must be the WSL one, or nothing is opened
        self.assertLess(nat.index("Find-WslHostAdapter (Get-WslHostAdapters) $gateway"), firewall)
        self.assertIn("-like 'vEthernet (WSL*'", function_body(self.text, "Get-WslHostAdapters"))
        # only ever the user's own variable; never machine-wide
        for match in re.finditer(r"SetEnvironmentVariable\('OLLAMA_HOST', [^)]*\)", self.code):
            self.assertTrue(match.group(0).endswith("'User')"), match.group(0))
        # set it; put it back (-Remove: two forms); put it back when the block rules went missing (two forms)
        self.assertEqual(len(re.findall(r"SetEnvironmentVariable\(", self.code)), 5)

    def test_firewall_rules_are_scoped_to_wsl(self):
        step = function_body(self.text, "Invoke-FirewallStep")
        self.assertIn("if (-not (Test-IsAdmin)) {", step)
        rules = re.findall(r"New-NetFirewallRule .*?-Profile Any\)", step, re.S)
        self.assertEqual(len(rules), 3)
        allow, block, local = rules
        for needle in ("-Name $RuleAllow", "-Direction Inbound", "-Action Allow", "-Protocol TCP",
                       "-LocalPort $FirewallPort", "-LocalAddress $FirewallGateway", "-RemoteAddress $range.cidr"):
            self.assertIn(needle, allow, needle)
        for needle in ("-Name $RuleBlock", "-Direction Inbound", "-Action Block", "-Protocol TCP",
                       "-LocalPort $FirewallPort", "-RemoteAddress $others"):
            self.assertIn(needle, block, needle)
        for needle in ("-Name $RuleBlockLocal", "-Direction Inbound", "-Action Block", "-Protocol TCP",
                       "-LocalPort $FirewallPort", "-LocalAddress $locals"):
            self.assertIn(needle, local, needle)
        # both block rules cover IPv6: Ollama on 0.0.0.0 listens on [::] too (one dual-stack Go socket)
        self.assertIn("$AllIPv6 = '::-ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff'", self.text)
        self.assertIn("$others = @(Get-BlockRemoteAddresses $FirewallGateway $FirewallPrefix)", step)
        self.assertIn("$locals = @(Get-BlockLocalAddresses $FirewallGateway)", step)
        for name in ("Get-BlockRemoteAddresses", "Get-BlockLocalAddresses"):
            self.assertIn("+ $AllIPv6)", function_body(self.text, name))
        # no rule is touched while Windows would not enforce the block rules
        add = step.index("Get-SubnetRange")
        self.assertLess(add, step.index("Get-FirewallProblem"))
        self.assertLess(step.index("Get-FirewallProblem"), step.index("Remove-OwnFirewallRules", add))
        self.assertEqual(self.code.count("[void](New-NetFirewallRule"), 3)
        # (the only other mention is the command printed for VM installations, scoped to the VM)
        self.assertEqual(self.code.count("New-NetFirewallRule"), 4)
        self.assertIn("-RemoteAddress <VM address>", function_body(self.text, "Write-SshHelp"))
        self.assertNotRegex(self.code, r"-RemoteAddress\s+'?(Any|LocalSubnet)")
        hyper = re.search(r"New-NetFirewallHyperVRule .*?-Action Allow\)", step, re.S).group(0)
        for needle in ("-Direction Outbound", "-VMCreatorId $WslCreatorId", "-Protocol TCP", "-RemotePorts $FirewallPort",
                       "-RemoteAddresses $FirewallGateway"):
            self.assertIn(needle, hyper, needle)
        self.assertLess(step.index("if ($FirewallHyperV) {"), step.index("New-NetFirewallHyperVRule"))
        # parameters of the elevated step are validated before they reach a cmdlet
        self.assertLess(step.index("$FirewallGateway -notmatch $IPv4Pattern"), step.index("New-NetFirewallRule"))
        self.assertIn("if ($PrefixLength -lt 8 -or $PrefixLength -gt 30)", function_body(self.text, "Get-SubnetRange"))
        self.assertIn("$WslCreatorId = '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}'", self.text)
        # removal only ever touches the rules of this script, by name
        removal = function_body(self.text, "Remove-OwnFirewallRules")
        self.assertEqual(re.findall(r"Remove-Net\w+ -Name (\$\w+)", removal), ["$name", "$RuleHyperV"])
        self.assertIn("foreach ($name in @($RuleAllow, $RuleBlock, $RuleBlockLocal)) {", removal)
        self.assertEqual(self.code.count("Remove-NetFirewallRule"), 1)

    def test_review_fixes_in_the_nat_path(self):
        nat = function_body(self.text, "Enable-NatAccess")
        # an empty adapter list (it arrives as $null) is a clean stop, not a StrictMode crash
        self.assertIn("if ($null -eq $adapter) { continue }", function_body(self.text, "Find-WslHostAdapter"))
        # the firewall must be enforcing before Ollama is opened behind it
        check = nat.index("$problem = Get-FirewallProblem")
        self.assertLess(check, nat.index("Invoke-Elevated $arguments $why"))
        self.assertLess(check, nat.index("[Environment]::SetEnvironmentVariable('OLLAMA_HOST'"))
        self.assertIn("Stop-Clean", nat[check:nat.index("Invoke-Elevated $arguments $why")])
        self.assertIn("Get-NetFirewallProfile -PolicyStore ActiveStore", function_body(self.text, "Get-FirewallProblem"))
        problem = function_body(self.text, "Get-FirewallEnforcementProblem")
        for needle in ("'Enabled'", "'AllowLocalFirewallRules'", "-eq 'False'"):
            self.assertIn(needle, problem)
        # re-runs are idempotent when the Hyper-V outbound default is "block" and our rule exists
        self.assertIn("(-not $needHyperV -or (Test-OwnHyperVRule))", nat)
        # rules that could not be renewed: an Ollama this guide opened goes back to 127.0.0.1
        failed = nat.index("'The firewall rules were not created")
        self.assertLess(failed, nat.index("Close-OllamaAgain $State $OllamaExe"))
        self.assertLess(nat.index("Close-OllamaAgain $State $OllamaExe"), nat.index("Stop-Setup $text"))
        again = function_body(self.text, "Close-OllamaAgain")
        self.assertLess(again.index("scope -ne 'all') { return $false }"), again.index("SetEnvironmentVariable"))
        self.assertLess(again.index("SetEnvironmentVariable"), again.index("Stop-OllamaApp"))
        # Windows' network question: both kinds of network ticked (WSL counts as public)
        self.assertIn('tick BOTH "Private networks" and "Public networks", then Allow', nat)
        self.assertNotIn("choose Allow", self.text)
        access = function_body(self.text, "Enable-Access")
        self.assertIn("$blocking = @(Get-OllamaBlockRules)", access)
        self.assertIn("-AssociatedNetFirewallRule $rule", function_body(self.text, "Get-OllamaBlockRules"))
        # the elevated step runs a local copy: an administrator does not see mapped or subst drives
        elevated = function_body(self.text, "Invoke-Elevated")
        runas = elevated[elevated.index("Write-Plain $Why"):]
        self.assertIn("Copy-Item -LiteralPath $ScriptPath -Destination $copy", runas)
        self.assertLess(runas.index("Copy-Item"), runas.index("-Verb RunAs"))
        self.assertIn("-ArgumentList $elevated -Verb RunAs", runas)
        self.assertIn("Remove-Item -LiteralPath $copy", runas[runas.index("finally"):])

    def test_stable_host_name(self):
        self.assertIn("$LlmHostName = '%s'" % HOST_NAME, self.text)
        self.assertTrue(HOST_NAME.endswith(".internal"))        # Ollama accepts such names on a loopback bind
        setter = function_body(self.text, "Set-DistroHostName")
        launcher = read("Start-Cybertron.ps1")
        update = function_body(launcher, "Update-LocalLlmHost")
        for body in (setter, update):
            self.assertIn("('/[[:space:]]' + $escaped + '$/d'), '/etc/hosts'", body)
            self.assertIn("'sed', '-i'", body)
        self.assertIn("('$s/$/\\n' + $Address + '\\t' + $HostName + '/'), '/etc/hosts'", setter)
        self.assertIn("('$s/$/\\n' + $address + '\\t' + $state.hostName + '/'), '/etc/hosts'", update)
        for needle in ("$HostName -notmatch $LlmHostPattern", "$Address -notmatch $IPv4Pattern"):
            self.assertLess(setter.index(needle), setter.index("Invoke-WslCaptured"))
        access = function_body(self.text, "Enable-Access")
        for needle in ("$network -eq 'mirrored'", "$address = '127.0.0.1'", "$network -eq 'nat'",
                       "Enable-NatAccess $Config $State $OllamaExe", "Test-FromDistro"):
            self.assertIn(needle, access)
        mirrored = access[access.index("$network -eq 'mirrored'"):access.index("elseif ($network -eq 'nat')")]
        for word in ("Invoke-Elevated", "SetEnvironmentVariable", "Enable-NatAccess"):
            self.assertNotIn(word, mirrored)        # mirrored mode changes nothing on the PC

    def test_provider_registration(self):
        self.assertIn("@{ 'X-Cybertron' = '1' }", function_body(self.text, "Invoke-GridApi"))
        register = function_body(self.text, "Register-Provider")
        self.assertLess(register.index("Find-OwnProvider"), register.index("'POST' '/api/providers'"))
        self.assertLess(register.index("'PUT' ('/api/providers/' + $id)"), register.index("'POST' '/api/providers'"))
        self.assertIn("'/test') $null 900", function_body(self.text, "Test-ProviderInGrid"))
        connect = function_body(self.text, "Connect-Provider")
        password = connect.index("-ne 'none'")
        self.assertLess(password, connect.index("Register-Provider"))
        branch = connect[password:connect.index("Register-Provider")]
        for needle in ("does not ask for passwords", "Settings > LLM Providers > Local", "Write-ProviderValues",
                       "return 'manual'"):
            self.assertIn(needle, branch)
        values = function_body(self.text, "Write-ProviderValues")
        for label in ("Base URL:", "Model:", "Context size:"):
            self.assertIn(label, values)
        # the server is reached the way the launcher reaches it
        for needle in ("'/api/auth'", "$Config.address", "'127.0.0.1'", "$request.Proxy = $null"):
            self.assertIn(needle, self.text)
        local = function_body(self.text, "Test-ModelLocally")
        for needle in ("tool_calls", "tool_call_id", "role = 'tool'", "/v1/chat/completions"):
            self.assertIn(needle, local + function_body(self.text, "Invoke-OllamaChat"))

    def test_remove_undoes_what_was_changed(self):
        remove = function_body(self.text, "Invoke-Remove")
        for needle in ("'DELETE' ('/api/providers/'", "Remove-DistroHostName", "$state.ollamaHostChanged",
                       "Get-FirewallStepArguments 'remove'", "Remove-Item -LiteralPath $StatePath"):
            self.assertIn(needle, remove, needle)
        # Ollama goes back to 127.0.0.1 before the rule that kept other networks out is dropped
        self.assertLess(remove.index("SetEnvironmentVariable('OLLAMA_HOST'"), remove.index("Get-FirewallStepArguments 'remove'"))
        self.assertNotIn("Stop-OllamaApp", remove[:remove.index("Confirm-Step '   Restart Ollama now")])
        # ... and the block rules stay while it still listens on all addresses (restart declined or pending)
        self.assertIn("else { $restartPending = $true }", remove)
        self.assertIn("Wait-OllamaApi ([int]$state.port) 60", remove)
        keep = remove.index("if ($present -and $running -and ($restartPending -or $stillOpen)) {")
        self.assertLess(remove.index("Get-OllamaListenAddresses"), keep)
        self.assertLess(keep, remove.index("Stop-Clean", keep))
        self.assertLess(remove.index("Stop-Clean", keep), remove.index("Get-FirewallStepArguments 'remove'"))
        self.assertIn("foreach ($name in $names) {", remove)
        self.assertIn("$names = @($RuleAllow, $RuleBlock, $RuleBlockLocal)", remove)

    def test_ssh_mode_is_explained_not_automated(self):
        main = function_body(self.text, "Invoke-Main")
        ssh = main.index("if ($config.mode -eq 'ssh') {")
        self.assertLess(ssh, main.index("Enable-Access"))
        self.assertLess(main.index("Write-SshHelp $config $state", ssh), main.index("return", ssh))
        helptext = function_body(self.text, "Write-SshHelp")
        for needle in ("not set up automatically", "OLLAMA_HOST=0.0.0.0", "-RemoteAddress <VM address>",
                       "Settings > LLM Providers > Local"):
            self.assertIn(needle, helptext)


class TestInstallerAndLauncherHooks(unittest.TestCase):
    def test_installer_hook_is_opt_in(self):
        text = read("Install-Cybertron.ps1")
        self.assertIn("[switch]$LocalLLM,", text)
        self.assertEqual(text.count("Invoke-LocalLlmGuide"), 2)             # the function and its one caller
        main = function_body(text, "Invoke-Main")
        hook = main.index("if ($LocalLLM) { Invoke-LocalLlmGuide }")
        for earlier in ("Install-ViaWsl $settings", "Install-WindowsSide $result", "if (-not $NoLaunch) {"):
            self.assertLess(main.index(earlier), hook, earlier)
        guide = function_body(text, "Invoke-LocalLlmGuide")
        self.assertIn("'Setup-LocalLLM.ps1'", guide)
        self.assertNotIn("Stop-Install", guide)     # the guide never fails a finished installation
        self.assertNotIn("-Yes", guide)             # ... and never runs unattended from here
        self.assertNotIn("Read-Host", text)
        for word in ("winget", "NetFirewall", "SetEnvironmentVariable"):     # all of that lives in the guide
            self.assertNotIn(word, text)

    def test_launcher_refreshes_the_name_and_never_fails_on_it(self):
        text = read("Start-Cybertron.ps1")
        self.assertIn("$LocalLlmStatePath = Join-Path $AppDir 'local-llm.json'", text)
        self.assertIn("$StatePath = Join-Path $AppDir 'local-llm.json'", read("Setup-LocalLLM.ps1"))
        self.assertIn("try { $llmAdvice = [string](Update-LocalLlmHost $config) } catch { $llmAdvice = '' }", text)
        update = function_body(text, "Update-LocalLlmHost")
        self.assertLess(update.index("if ($null -eq $state) { return '' }"), update.index("'wsl.exe'"))
        self.assertLess(update.index("if ($Config.mode -ne 'wsl') { return '' }"), update.index("'wsl.exe'"))
        self.assertIn("'ip', '-4', 'route', 'show', 'default'", update)
        self.assertIn("$address = '127.0.0.1'", update)
        self.assertLess(update.index("$address -notmatch '^\\d{1,3}(\\.\\d{1,3}){3}$'"), update.index("'sed', '-i'"))
        state = function_body(text, "Read-LocalLlmState")
        self.assertIn("\\.internal$') { return $null }", state)             # only our kind of name is written as root
        # nothing in the launcher needs administrator rights or changes Windows
        for word in ("RunAs", "NetFirewall", "SetEnvironmentVariable"):
            self.assertNotIn(word, text)
        main = text[text.index("$ready = Wait-ForGrid $config"):]
        self.assertLess(main.index("Update-LocalLlmHost $config"), main.index("Open-GridWindow $url"))

    def test_powershell_self_test_covers_the_guide(self):
        text = read("tests/Test-CybertronScripts.ps1")
        for needle in ("'Setup-LocalLLM.ps1')) {", ". (Join-Path $windowsDir 'Setup-LocalLLM.ps1')", "Select-ModelTier",
                       "Get-ComplementRanges", "ConvertFrom-OllamaHost", "Find-OwnProvider", "Get-LocalLlmAdvice",
                       "Get-BlockRemoteAddresses", "Get-BlockLocalAddresses", "Get-FirewallEnforcementProblem",
                       "Select-OllamaBlockRules", "Find-WslHostAdapter"):
            self.assertIn(needle, text, needle)

    def test_docs(self):
        readme = " ".join((REPO / "README.md").read_text(encoding="utf-8").split())
        windows = " ".join((WINDOWS / "README.md").read_text(encoding="utf-8").split())
        for doc in (readme, windows):
            for needle in ("Setup-LocalLLM.ps1", "-DryRun", "-Remove", HOST_NAME, "OLLAMA_HOST"):
                self.assertIn(needle, doc, needle)
        for needle in ("local-llm-models.json", "-LocalLLM", "Cybertron-LocalLLM-Allow-WSL", "Cybertron-LocalLLM-Block-Others",
                       "Cybertron-LocalLLM-Block-OtherAddresses", "IPv6", "Public networks",
                       "mirrored", "NAT", "local-llm.json", "ollama rm", "-Mode ssh", "-NoElevate", "-Model"):
            self.assertIn(needle, windows, needle)


if __name__ == "__main__":
    unittest.main()
