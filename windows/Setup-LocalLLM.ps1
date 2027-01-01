<#
.SYNOPSIS
    Guided set-up of a local LLM for Cybertron on this PC: checks the hardware,
    recommends a model, installs Ollama and the model, makes Ollama reachable
    from WSL (not from other networks; Cybertron's own firewall keeps its program
    accounts away from the Ollama port), registers it as an LLM provider in
    Cybertron and tests it.

.DESCRIPTION
    Safe to run again at any time: every step first looks at what is already
    there. Nothing is changed without a question (or -Yes).

    What it does, in order:
      1. Hardware: graphics card and its dedicated memory, system memory, free
         disk space where Ollama keeps its models.
      2. Recommendation from windows\local-llm-models.json (a model that calls
         tools and fits the graphics card together with its context window).
         Below about 8 GB of GPU memory it says plainly that a cloud or company
         provider is the better choice, and lets you continue anyway.
      3. Ollama: uses an installed one, or offers "winget install Ollama.Ollama".
      4. Model: "ollama pull", then a small alias model "cybertron-<name>" that
         only sets the context window (the OpenAI-compatible API of Ollama has
         no other way to set it). The alias shares the downloaded files.
      5. Reachability (WSL installations):
         mirrored WSL networking: nothing to change; Ollama stays on 127.0.0.1.
         NAT WSL networking (the default): Ollama has to listen beyond
         127.0.0.1, so FIRST three Windows firewall rules are added (administrator
         rights, one UAC question): allow TCP 11434 only from the WSL virtual
         network to the WSL address of this PC, and block it from every other
         address, IPv6 included. THEN the user environment variable
         OLLAMA_HOST=0.0.0.0 is set and Ollama is restarted. Other WSL
         distributions share the WSL network and can reach Ollama too.
         The distribution reaches the PC under the fixed name
         windows-host.cybertron.internal (a line in its /etc/hosts). The launcher
         Start-Cybertron.ps1 refreshes that line at every start, because the
         address of the PC inside WSL can change when Windows restarts.
      6. Provider: created (or updated, never duplicated) through the Cybertron
         API, then tested with Cybertron's own provider test: a chat reply and a
         tool call, from inside the distribution.

    -Mode ssh installations (Cybertron in a VM or on another machine): steps 1-4
    are done; step 5 and 6 are explained but not automated (see the README).

    What is remembered: %LOCALAPPDATA%\Cybertron\local-llm.json.

    Works with Windows PowerShell 5.1.

.PARAMETER DryRun
    Detect and recommend only. Changes nothing, installs nothing, asks nothing.
.PARAMETER Model
    Ollama model tag to use (for example qwen3:8b) instead of asking. A tag that
    is not in local-llm-models.json is accepted with a warning.
.PARAMETER ContextTokens
    Context window to configure. Default: the value from local-llm-models.json
    (8192 for a model that is not in it).
.PARAMETER GpuMemoryGb
    Dedicated GPU memory in GB, when the detection is wrong.
.PARAMETER Yes
    Answer every question of this script with yes (Windows may still ask for
    administrator rights, and winget may still show a licence question).
.PARAMETER NoElevate
    Never open an administrator window: print the exact command instead.
.PARAMETER Remove
    Undo: delete the firewall rules, the OLLAMA_HOST setting this script made,
    the host name in the distribution and the provider this script created.
    Ollama and the downloaded models stay; the script says how to remove them.
.PARAMETER FirewallStep
    Internal (the administrator part): add | remove. Run by this script itself.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\windows\Setup-LocalLLM.ps1 -DryRun

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\windows\Setup-LocalLLM.ps1

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\windows\Setup-LocalLLM.ps1 -Model qwen3:8b -Yes

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\windows\Setup-LocalLLM.ps1 -Remove
#>
[CmdletBinding()]
param(
    [switch]$DryRun,
    [string]$Model = '',
    [ValidateRange(0, 1048576)]
    [int]$ContextTokens = 0,
    [ValidateRange(0, 1024)]
    [double]$GpuMemoryGb = 0,
    [switch]$Yes,
    [switch]$NoElevate,
    [switch]$Remove,
    [ValidateSet('none', 'add', 'remove')]
    [string]$FirewallStep = 'none',
    [string]$FirewallGateway = '',
    [ValidateRange(0, 32)]
    [int]$FirewallPrefix = 0,
    [ValidateRange(0, 65535)]
    [int]$FirewallPort = 0,
    [switch]$FirewallNoBlock,
    [switch]$FirewallHyperV
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
# wsl.exe prints UTF-16 unless this is set (old versions ignore it:
# Invoke-Captured copes with both).
$env:WSL_UTF8 = '1'

$ScriptPath = $PSCommandPath
$AppDir = Join-Path $env:LOCALAPPDATA 'Cybertron'
$ConfigPath = Join-Path $AppDir 'config.json'
$StatePath = Join-Path $AppDir 'local-llm.json'
$ModelTablePath = Join-Path $PSScriptRoot 'local-llm-models.json'

# The name under which the Cybertron distribution reaches this PC. It ends in
# ".internal" on purpose: Ollama answers requests for such names also while it
# listens on 127.0.0.1 only (mirrored WSL networking), where it refuses other
# host names.
$LlmHostName = 'windows-host.cybertron.internal'
$LlmHostPattern = '^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*\.internal$'
$DefaultOllamaPort = 11434
$ProviderName = 'Local (Ollama on this PC)'
$AliasPrefix = 'cybertron-'
$RuleAllow = 'Cybertron-LocalLLM-Allow-WSL'
$RuleBlock = 'Cybertron-LocalLLM-Block-Others'
$RuleBlockLocal = 'Cybertron-LocalLLM-Block-OtherAddresses'
# Every IPv6 address, as a firewall address range. Ollama on 0.0.0.0 listens on
# [::] as well (Go opens one socket for IPv4 and IPv6), so the block rules
# cover IPv6 too.
$AllIPv6 = '::-ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff'
$RuleHyperV = 'Cybertron-LocalLLM-HyperV'
$RuleGroup = 'Cybertron local LLM'
# The VMCreatorId of WSL in the Hyper-V firewall (Microsoft documentation).
$WslCreatorId = '{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}'
$ModelPattern = '^[a-z0-9][a-z0-9._/-]*(:[A-Za-z0-9._-]+)?$'
$IPv4Pattern = '^\d{1,3}(\.\d{1,3}){3}$'
$NamePattern = '^[A-Za-z0-9._-]+$'
$DisplayClassKey = 'HKLM:\SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}'
$PowerShellExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$script:CleanStop = $false
$script:TestFailed = $false

function Write-Step([string]$Text) {
    Write-Host ''
    Write-Host ('>> ' + $Text) -ForegroundColor Cyan
}

function Write-Note([string]$Text) {
    Write-Host ('   ' + $Text) -ForegroundColor DarkGray
}

function Write-Plain([string]$Text) {
    Write-Host ('   ' + $Text)
}

function Stop-Setup([string]$Text) {
    throw $Text
}

# Ends the guide without calling it a failure: something only the user can do
# comes first (the message says what).
function Stop-Clean([string]$Text) {
    $script:CleanStop = $true
    throw $Text
}

function Test-IsAdmin {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($identity)
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

# Runs a native executable and captures its output without letting stderr text
# become a terminating error (Windows PowerShell 5.1 quirk).
function Invoke-Captured([string]$Exe, [string[]]$Arguments) {
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $raw = & $Exe @Arguments 2>&1
        $code = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previous
    }
    $lines = @()
    foreach ($item in @($raw)) {
        if ($null -eq $item) { continue }
        # wsl.exe may still answer in UTF-16: drop the interleaved NULs.
        $lines += ([string]$item).Replace([string][char]0, '').TrimEnd()
    }
    return New-Object PSObject -Property @{ Code = $code; Lines = $lines; Text = ($lines -join "`n") }
}

function Format-Argument([string]$Value) {
    if ($Value -eq '') { return '""' }
    if ($Value -match '[\s;&|<>^$]') {
        if ($Value.EndsWith('\')) { $Value = $Value + '\' }
        return '"' + $Value + '"'
    }
    return $Value
}

# Runs a native executable attached to this console (live output: download
# progress) and returns its exit code.
function Invoke-Streamed([string]$Exe, [string[]]$Arguments) {
    $quoted = @()
    foreach ($argument in $Arguments) { $quoted += (Format-Argument $argument) }
    $process = Start-Process -FilePath $Exe -ArgumentList ($quoted -join ' ') -NoNewWindow -PassThru
    $null = $process.Handle
    $process.WaitForExit()
    return $process.ExitCode
}

function Invoke-WslCaptured([string]$Distro, [string[]]$Command) {
    return Invoke-Captured 'wsl.exe' (@('-d', $Distro, '-u', 'root', '--exec') + $Command)
}

function Get-Field($Object, [string]$Name, $Default) {
    if ($null -eq $Object) { return $Default }
    if ($Object -is [System.Collections.IDictionary]) {
        if ($Object.Contains($Name) -and $null -ne $Object[$Name] -and ([string]$Object[$Name]) -ne '') { return $Object[$Name] }
        return $Default
    }
    $property = $Object.PSObject.Properties[$Name]
    if ($null -ne $property -and $null -ne $property.Value -and ([string]$property.Value) -ne '') { return $property.Value }
    return $Default
}

function ConvertTo-Flag($Value) {
    if ($Value -is [bool]) { return $Value }
    return (([string]$Value) -eq 'True' -or ([string]$Value) -eq '1')
}

# A yes/no question. -Yes answers yes; without a console the answer is no.
function Confirm-Step([string]$Question, [bool]$DefaultYes) {
    if ($Yes) { return $true }
    $hint = '[y/N]'
    if ($DefaultYes) { $hint = '[Y/n]' }
    $answer = ''
    try { $answer = [string](Read-Host ($Question + ' ' + $hint)) }
    catch { return $false }
    $answer = $answer.Trim().ToLower()
    if ($answer -eq '') { return $DefaultYes }
    return ($answer -eq 'y' -or $answer -eq 'yes')
}

function Format-Gb([double]$Value) {
    return ([math]::Round($Value, 1)).ToString([Globalization.CultureInfo]::InvariantCulture) + ' GB'
}

# ---------------------------------------------------------------------------
# Hardware (read-only)
# ---------------------------------------------------------------------------

function Get-GpuVendor([string]$Name, [string]$DeviceId) {
    $text = ($Name + ' ' + $DeviceId).ToUpper()
    if ($text -match 'NVIDIA|VEN_10DE') { return 'NVIDIA' }
    if ($text -match '\bAMD\b|RADEON|\bATI\b|VEN_1002') { return 'AMD' }
    if ($text -match 'INTEL|VEN_8086') { return 'Intel' }
    if ($text -match 'QUALCOMM|ADRENO') { return 'Qualcomm' }
    return 'unknown'
}

# 'discrete' (its own memory: what a model can live in), 'integrated' (shares
# the system memory) or 'virtual' (basic / remote / mirror display drivers).
function Get-GpuKind([string]$Name) {
    if ($Name -match 'Basic (Display|Render)|Remote Display|Remote Desktop|Hyper-V|Indirect Display|Virtual|IddCx|Parsec|DisplayLink|spacedesk|Citrix|Mirror|TeamViewer|AnyDesk') { return 'virtual' }
    $vendor = Get-GpuVendor $Name ''
    if ($vendor -eq 'NVIDIA') { return 'discrete' }
    if ($vendor -eq 'AMD') {
        if ($Name -match '\bRX\b|Radeon(\(TM\))?\s+Pro|FirePro|Radeon(\(TM\))?\s+VII') { return 'discrete' }
        return 'integrated'
    }
    if ($vendor -eq 'Intel') {
        if ($Name -match 'Arc(\(TM\))?\s+(Pro\s+)?[AB]\d{3}') { return 'discrete' }
        return 'integrated'
    }
    return 'integrated'
}

# A registry value holding a memory size: QWORD, DWORD (negative above 2 GB
# once read as Int32) or the same as raw bytes.
function ConvertTo-MemoryBytes($Value) {
    if ($null -eq $Value) { return [long]0 }
    if ($Value -is [byte[]]) {
        if ($Value.Length -ge 8) {
            $wide = [BitConverter]::ToUInt64($Value, 0)
            if ($wide -gt [uint64][long]::MaxValue) { return [long]0 }
            return [long]$wide
        }
        if ($Value.Length -ge 4) { return [long][BitConverter]::ToUInt32($Value, 0) }
        return [long]0
    }
    if ($Value -is [int]) {
        if ($Value -lt 0) { return ([long]$Value + 4294967296) }
        return [long]$Value
    }
    try { return [long]$Value } catch { return [long]0 }
}

function New-GpuRecord([string]$Name, [string]$Vendor, [double]$MemoryGb, [string]$Source) {
    return @{ name = $Name; vendor = $Vendor; kind = (Get-GpuKind $Name); memoryGb = [math]::Round($MemoryGb, 1); source = $Source }
}

# "name, MiB" lines of: nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits
function ConvertFrom-NvidiaSmi([string[]]$Lines) {
    $found = @()
    foreach ($line in @($Lines)) {
        if ([string]$line -match '^\s*(.+?)\s*,\s*(\d+)\s*$') {
            # Both values first: the -notmatch below replaces $Matches when the name contains NVIDIA.
            $name = $Matches[1]
            $memoryMib = [double]$Matches[2]
            if ($name -notmatch 'NVIDIA') { $name = 'NVIDIA ' + $name }
            $record = New-GpuRecord $name 'NVIDIA' ($memoryMib / 1024) 'nvidia-smi'
            $record.kind = 'discrete'
            $found += $record
        }
    }
    return $found
}

function Get-NvidiaGpus {
    $tool = Get-Command 'nvidia-smi.exe' -ErrorAction SilentlyContinue
    if ($null -eq $tool) { return @() }
    try {
        $result = Invoke-Captured 'nvidia-smi.exe' @('--query-gpu=name,memory.total', '--format=csv,noheader,nounits')
        if ($result.Code -ne 0) { return @() }
        return @(ConvertFrom-NvidiaSmi $result.Lines)
    }
    catch { return @() }
}

# The display adapters of this PC with the memory size their driver wrote to
# the registry (HardwareInformation.qwMemorySize: Win32_VideoController's
# AdapterRAM is a 32-bit value and stops at 4 GB).
function Get-RegistryGpus {
    $present = @()
    try {
        foreach ($controller in @(Get-CimInstance -ClassName Win32_VideoController -ErrorAction Stop)) {
            if ($null -ne $controller.Name) { $present += [string]$controller.Name }
        }
    }
    catch { $present = @() }
    $found = @()
    $seen = @{}
    foreach ($key in @(Get-ChildItem -LiteralPath $DisplayClassKey -ErrorAction SilentlyContinue)) {
        if ($key.PSChildName -notmatch '^\d{4}$') { continue }
        $name = [string]$key.GetValue('DriverDesc', '')
        if ($name -eq '') { continue }
        # Entries of adapters that were removed stay in the registry.
        if (@($present).Count -gt 0 -and @($present) -notcontains $name) { continue }
        $bytes = ConvertTo-MemoryBytes $key.GetValue('HardwareInformation.qwMemorySize', $null)
        if ($bytes -le 0) { $bytes = ConvertTo-MemoryBytes $key.GetValue('HardwareInformation.MemorySize', $null) }
        $id = $name + '|' + $bytes
        if ($seen.ContainsKey($id)) { continue }
        $seen[$id] = $true
        $deviceId = [string]$key.GetValue('MatchingDeviceId', '')
        $found += (New-GpuRecord $name (Get-GpuVendor $name $deviceId) ($bytes / 1GB) 'registry')
    }
    return $found
}

# The largest discrete adapter, or $null when there is none.
function Select-BestGpu($Gpus) {
    $best = $null
    foreach ($gpu in @($Gpus)) {
        if ($gpu.kind -ne 'discrete') { continue }
        if ($null -eq $best -or $gpu.memoryGb -gt $best.memoryGb) { $best = $gpu }
    }
    return $best
}

function Get-OllamaModelsDir {
    foreach ($scope in @('Process', 'User', 'Machine')) {
        $value = [Environment]::GetEnvironmentVariable('OLLAMA_MODELS', $scope)
        if ($null -ne $value -and $value.Trim() -ne '') { return $value.Trim() }
    }
    return (Join-Path $env:USERPROFILE '.ollama\models')
}

function Get-DiskFreeGb([string]$Path) {
    try {
        $root = [IO.Path]::GetPathRoot($Path)
        if ($null -eq $root -or $root -eq '') { return -1.0 }
        $drive = New-Object IO.DriveInfo($root)
        return [math]::Round($drive.AvailableFreeSpace / 1GB, 1)
    }
    catch { return -1.0 }
}

function Get-Hardware {
    $gpus = @(Get-NvidiaGpus)
    $registry = @(Get-RegistryGpus)
    foreach ($gpu in $registry) {
        # nvidia-smi already described the NVIDIA cards (and more exactly).
        if ($gpu.vendor -eq 'NVIDIA' -and @($gpus | Where-Object { $_.vendor -eq 'NVIDIA' }).Count -gt 0) { continue }
        $gpus += $gpu
    }
    $ramGb = 0.0
    try { $ramGb = [math]::Round((Get-CimInstance -ClassName Win32_ComputerSystem -ErrorAction Stop).TotalPhysicalMemory / 1GB, 1) }
    catch { $ramGb = 0.0 }
    $modelsDir = Get-OllamaModelsDir
    return @{
        gpus       = $gpus
        gpu        = (Select-BestGpu $gpus)
        ramGb      = $ramGb
        modelsDir  = $modelsDir
        diskFreeGb = (Get-DiskFreeGb $modelsDir)
    }
}

function Write-Hardware($Hardware) {
    if (@($Hardware.gpus).Count -eq 0) { Write-Plain 'Graphics card:  none found' }
    foreach ($gpu in @($Hardware.gpus)) {
        $memory = 'memory size unknown'
        if ($gpu.memoryGb -gt 0) { $memory = (Format-Gb $gpu.memoryGb) + ' of its own memory' }
        $kind = 'a separate graphics card'
        if ($gpu.kind -eq 'integrated') { $kind = 'built into the processor: it shares the system memory and does not count' }
        if ($gpu.kind -eq 'virtual') { $kind = 'a basic or remote display driver: ignored' }
        Write-Plain ("Graphics card:  $($gpu.name) - $memory ($kind)")
    }
    if ($Hardware.ramGb -gt 0) { Write-Plain ('System memory:  ' + (Format-Gb $Hardware.ramGb)) }
    else { Write-Plain 'System memory:  could not be read' }
    $free = 'could not be read'
    if ($Hardware.diskFreeGb -ge 0) { $free = (Format-Gb $Hardware.diskFreeGb) + ' free' }
    Write-Plain ("Model folder:   $($Hardware.modelsDir) - $free")
}

# ---------------------------------------------------------------------------
# The model table (local-llm-models.json) and the recommendation (pure)
# ---------------------------------------------------------------------------

function Read-ModelTable([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { Stop-Setup "The model table is missing: $Path (it belongs next to this script)." }
    try { $table = (Get-Content -LiteralPath $Path -Raw) | ConvertFrom-Json }
    catch { Stop-Setup "The model table $Path is not valid JSON: $($_.Exception.Message)" }
    if (@(Get-Field $table 'tiers' @()).Count -eq 0) { Stop-Setup "The model table $Path has no tiers." }
    return $table
}

# GPU memory a model can use: what the card has minus what the Windows desktop
# keeps for itself.
function Get-UsableGpuGb([double]$MemoryGb, [double]$ReserveGb) {
    $usable = $MemoryGb - $ReserveGb
    if ($usable -lt 0) { return 0.0 }
    return [math]::Round($usable, 1)
}

# The highest tier this much usable GPU memory reaches (tiers are ordered).
# A quarter of a GB of slack: cards report a little less than their nominal size.
function Select-ModelTier($Table, [double]$UsableGb) {
    $chosen = $null
    foreach ($tier in @($Table.tiers)) {
        if (($UsableGb + 0.25) -ge [double]$tier.min_usable_gpu_gb) { $chosen = $tier }
    }
    if ($null -eq $chosen) { $chosen = @($Table.tiers)[0] }
    return $chosen
}

# The table entry for a tag: from this tier, else from the nearest lower tier,
# else from any tier; $null for a tag the table does not know.
function Find-TableModel($Table, $Tier, [string]$Tag) {
    $tiers = @($Table.tiers)
    $index = 0
    for ($i = 0; $i -lt $tiers.Count; $i++) {
        if ([string]$tiers[$i].id -eq [string]$Tier.id) { $index = $i }
    }
    $order = @()
    for ($i = $index; $i -ge 0; $i--) { $order += $i }
    for ($i = $index + 1; $i -lt $tiers.Count; $i++) { $order += $i }
    foreach ($i in $order) {
        foreach ($entry in @($tiers[$i].models)) {
            if ([string]$entry.tag -eq $Tag) { return $entry }
        }
    }
    return $null
}

function New-CustomModel([string]$Tag) {
    return New-Object PSObject -Property @{
        tag = $Tag; download_gb = 0.0; context_tokens = 8192; max_context_tokens = 0; max_output_tokens = 2048
        est_memory_gb = 0.0; tools = $false; vision = $false; library_url = ''
        note = 'Not in the Cybertron model table: tool calling and memory use were not checked.'
    }
}

# The name of the alias model that carries the context window.
function ConvertTo-AliasName([string]$Tag) {
    return $AliasPrefix + (($Tag.ToLower() -replace '[:/]', '-') -replace '[^a-z0-9._-]', '')
}

function Write-Model($Model, [string]$Prefix) {
    $vision = 'no'
    if (ConvertTo-Flag $Model.vision) { $vision = 'yes' }
    $size = 'size unknown'
    if ([double]$Model.download_gb -gt 0) { $size = (Format-Gb ([double]$Model.download_gb)) + ' download' }
    $memory = ''
    if ([double]$Model.est_memory_gb -gt 0) { $memory = ', about ' + (Format-Gb ([double]$Model.est_memory_gb)) + ' of memory in use' }
    Write-Host ("   $Prefix$($Model.tag)") -ForegroundColor White
    Write-Plain ("      $size, context $($Model.context_tokens) tokens$memory, sees pictures: $vision")
    Write-Note ('      ' + [string]$Model.note)
}

# ---------------------------------------------------------------------------
# HTTP (Ollama on this PC, the Cybertron API)
# ---------------------------------------------------------------------------

# One HTTP request without a proxy. Returns status (0 = no answer), text, json
# (parsed when possible) and error.
function Invoke-Http([string]$Method, [string]$Url, [string]$Body, [int]$TimeoutSeconds, $Headers) {
    $result = @{ status = 0; text = ''; json = $null; error = '' }
    $response = $null
    try {
        $request = [System.Net.WebRequest]::Create($Url)
        $request.Method = $Method
        $request.Timeout = $TimeoutSeconds * 1000
        $request.ReadWriteTimeout = $TimeoutSeconds * 1000
        $request.Proxy = $null
        $request.ServicePoint.Expect100Continue = $false
        if ($null -ne $Headers) {
            foreach ($key in @($Headers.Keys)) { $request.Headers.Add([string]$key, [string]$Headers[$key]) }
        }
        if ($Method -ne 'GET') {
            $bytes = [Text.Encoding]::UTF8.GetBytes($Body)
            $request.ContentType = 'application/json'
            $request.ContentLength = $bytes.Length
            if ($bytes.Length -gt 0) {
                $stream = $request.GetRequestStream()
                $stream.Write($bytes, 0, $bytes.Length)
                $stream.Close()
            }
        }
        $response = $request.GetResponse()
        $result.status = [int]$response.StatusCode
        $reader = New-Object System.IO.StreamReader($response.GetResponseStream())
        $result.text = $reader.ReadToEnd()
        $reader.Close()
    }
    catch {
        $problem = $_.Exception
        $result.error = $problem.Message
        while ($null -ne $problem -and -not ($problem -is [System.Net.WebException])) { $problem = $problem.InnerException }
        if ($null -ne $problem -and $null -ne $problem.Response) {
            try {
                $result.status = [int]$problem.Response.StatusCode
                $reader = New-Object System.IO.StreamReader($problem.Response.GetResponseStream())
                $result.text = $reader.ReadToEnd()
                $reader.Close()
                $problem.Response.Close()
            }
            catch { }
        }
    }
    finally {
        if ($null -ne $response) { $response.Close() }
    }
    if ($result.text -ne '') {
        try { $result.json = ($result.text | ConvertFrom-Json) } catch { $result.json = $null }
    }
    return $result
}

function ConvertTo-JsonText($Value) {
    return (ConvertTo-Json -InputObject $Value -Depth 12 -Compress)
}

# Why a request failed, in one line.
function Get-HttpProblem($Result) {
    $detail = [string](Get-Field $Result.json 'error' '')
    if ($detail -eq '') { $detail = [string]$Result.text }
    if ($detail.Length -gt 300) { $detail = $detail.Substring(0, 300) }
    if ($Result.status -eq 0) { return ('no answer (' + $Result.error + ')') }
    return ('HTTP ' + $Result.status + ' ' + $detail).Trim()
}

# ---------------------------------------------------------------------------
# Ollama on this PC
# ---------------------------------------------------------------------------

function Find-Ollama {
    $command = Get-Command 'ollama.exe' -ErrorAction SilentlyContinue
    if ($null -ne $command) { return [string]$command.Source }
    $candidates = @((Join-Path $env:LOCALAPPDATA 'Programs\Ollama\ollama.exe'))
    if ($env:ProgramFiles) { $candidates += (Join-Path $env:ProgramFiles 'Ollama\ollama.exe') }
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate) { return $candidate }
    }
    return ''
}

function Get-OllamaUrl([int]$Port) {
    return 'http://127.0.0.1:' + $Port
}

# The version the running Ollama reports, or '' when it does not answer.
function Get-OllamaApiVersion([int]$Port) {
    $answer = Invoke-Http 'GET' ((Get-OllamaUrl $Port) + '/api/version') '' 3 $null
    if ($answer.status -ne 200) { return '' }
    return [string](Get-Field $answer.json 'version' 'unknown')
}

function Wait-OllamaApi([int]$Port, [int]$Seconds) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        $version = Get-OllamaApiVersion $Port
        if ($version -ne '') { return $version }
        Start-Sleep -Milliseconds 700
    }
    return ''
}

# Starts the Ollama tray application (or, without it, "ollama serve"). The new
# process inherits the environment of this one: $ExtraHost is put there first,
# because a just changed user variable is not in it yet.
function Start-OllamaApp([string]$OllamaExe, [string]$ExtraHost) {
    if ($ExtraHost -ne '') { $env:OLLAMA_HOST = $ExtraHost }
    $app = Join-Path (Split-Path -Parent $OllamaExe) 'ollama app.exe'
    if (Test-Path -LiteralPath $app) {
        Start-Process -FilePath $app | Out-Null
        return
    }
    Start-Process -FilePath $OllamaExe -ArgumentList 'serve' -WindowStyle Hidden | Out-Null
}

function Stop-OllamaApp {
    foreach ($name in @('ollama app', 'ollama')) {
        foreach ($process in @(Get-Process -Name $name -ErrorAction SilentlyContinue)) {
            Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
        }
    }
    Start-Sleep -Seconds 2
}

function Get-OllamaModels([int]$Port) {
    $answer = Invoke-Http 'GET' ((Get-OllamaUrl $Port) + '/api/tags') '' 10 $null
    $names = @()
    if ($answer.status -ne 200) { return $names }
    foreach ($entry in @(Get-Field $answer.json 'models' @())) {
        $name = [string](Get-Field $entry 'name' '')
        if ($name -ne '') { $names += $name }
    }
    return $names
}

# Is this tag among the installed models ("name" equals "name:latest")?
function Test-ModelInstalled([string[]]$Installed, [string]$Tag) {
    $wanted = $Tag.ToLower()
    if ($wanted -notmatch ':') { $wanted = $wanted + ':latest' }
    foreach ($name in @($Installed)) {
        $have = ([string]$name).ToLower()
        if ($have -notmatch ':') { $have = $have + ':latest' }
        if ($have -eq $wanted) { return $true }
    }
    return $false
}

# 'yes', 'no' or 'unknown': does Ollama itself say the model can call tools?
function Get-ModelToolSupport([int]$Port, [string]$Tag) {
    $answer = Invoke-Http 'POST' ((Get-OllamaUrl $Port) + '/api/show') (ConvertTo-JsonText @{ model = $Tag }) 20 $null
    if ($answer.status -ne 200) { return 'unknown' }
    $capabilities = @(Get-Field $answer.json 'capabilities' @())
    if ($capabilities.Count -eq 0) { return 'unknown' }
    if ($capabilities -contains 'tools') { return 'yes' }
    return 'no'
}

function Get-WingetCommand([string]$PackageId) {
    return @('install', '--id', $PackageId, '-e', '--source', 'winget')
}

function Install-Ollama($Table) {
    $packageId = [string](Get-Field $Table.ollama 'winget_id' 'Ollama.Ollama')
    $download = [string](Get-Field $Table.ollama 'download_url' 'https://ollama.com/download/windows')
    if ($packageId -notmatch '^[A-Za-z0-9.-]+$') { Stop-Setup 'The winget package id in the model table is not valid.' }
    $winget = Get-Command 'winget.exe' -ErrorAction SilentlyContinue
    if ($null -eq $winget) {
        Stop-Clean (@(
            'Ollama is not installed, and this PC has no winget to install it with.',
            "Download and install Ollama from:  $download",
            '(it needs no administrator rights), then run this guide again.'
        ) -join "`n")
    }
    $arguments = Get-WingetCommand $packageId
    Write-Plain 'Ollama is not installed. It can be installed now with:'
    Write-Host ('       winget ' + ($arguments -join ' ')) -ForegroundColor White
    Write-Note '(the installer of Ollama: per user, no administrator rights, about 4 GB; winget may ask you to accept its terms)'
    if (-not (Confirm-Step '   Install Ollama now?' $true)) {
        Stop-Clean "Ollama was not installed. Install it yourself (the command above, or $download) and run this guide again."
    }
    $code = Invoke-Streamed 'winget.exe' $arguments
    if ($code -ne 0) { Stop-Setup "winget ended with exit code $code. Install Ollama from $download and run this guide again." }
}

# One chat completion on the OpenAI-compatible endpoint of the local Ollama.
function Invoke-OllamaChat([int]$Port, $Body) {
    return Invoke-Http 'POST' ((Get-OllamaUrl $Port) + '/v1/chat/completions') (ConvertTo-JsonText $Body) 900 $null
}

function Get-ChatMessage($Answer) {
    $choices = @(Get-Field $Answer.json 'choices' @())
    if ($choices.Count -eq 0) { return $null }
    return (Get-Field $choices[0] 'message' $null)
}

# Do these tool-call arguments (a JSON text) ask for 17 + 25?
function Test-AddArguments([string]$ArgumentsJson) {
    try { $parsed = $ArgumentsJson | ConvertFrom-Json } catch { return $false }
    $numbers = @([string](Get-Field $parsed 'a' ''), [string](Get-Field $parsed 'b' '')) | Sort-Object
    return (($numbers -join ',') -eq '17,25')
}

# The test on this PC: a reply, then a full tool-call round trip (the model
# asks for the tool, gets the result back and uses it). Returns
# @{ chat = @{ ok; detail }; tools = @{ ok; detail } }.
function Test-ModelLocally([int]$Port, [string]$ModelName) {
    $out = @{ chat = @{ ok = $false; detail = '' }; tools = @{ ok = $false; detail = 'not run' } }
    $started = Get-Date
    $answer = Invoke-OllamaChat $Port @{
        model = $ModelName; stream = $false; max_tokens = 512
        messages = @(@{ role = 'user'; content = 'Connection test. Reply with the single word: pong' })
    }
    $message = Get-ChatMessage $answer
    if ($answer.status -ne 200 -or $null -eq $message) {
        $out.chat.detail = Get-HttpProblem $answer
        return $out
    }
    $seconds = [math]::Round(((Get-Date) - $started).TotalSeconds, 1)
    $text = [string](Get-Field $message 'content' '')
    if ($text.Length -gt 80) { $text = $text.Substring(0, 80) }
    $out.chat.ok = $true
    $out.chat.detail = "answered in $seconds s: " + $text.Trim()

    $tools = @(@{
        type = 'function'
        'function' = @{
            name = 'add'; description = 'Add two integers and return the sum.'
            parameters = @{ type = 'object'; properties = @{ a = @{ type = 'integer' }; b = @{ type = 'integer' } }; required = @('a', 'b') }
        }
    })
    $question = @{ role = 'user'; content = 'What is 17 plus 25? Call the add tool to compute it and wait for its result.' }
    $answer = Invoke-OllamaChat $Port @{ model = $ModelName; stream = $false; max_tokens = 1024; messages = @($question); tools = $tools }
    $message = Get-ChatMessage $answer
    if ($answer.status -ne 200 -or $null -eq $message) {
        $out.tools.detail = Get-HttpProblem $answer
        return $out
    }
    $calls = @(Get-Field $message 'tool_calls' @())
    if ($calls.Count -eq 0) {
        $out.tools.detail = 'the model answered in text instead of calling the tool'
        return $out
    }
    $call = $calls[0]
    $called = Get-Field $call 'function' $null
    $name = [string](Get-Field $called 'name' '')
    $arguments = [string](Get-Field $called 'arguments' '{}')
    if ($name -ne 'add') {
        $out.tools.detail = "the model called a tool that does not exist: $name"
        return $out
    }
    if (-not (Test-AddArguments $arguments)) {
        $out.tools.detail = "the model called the tool with wrong arguments: $arguments"
        return $out
    }
    $callId = [string](Get-Field $call 'id' 'call_1')
    $echo = @{
        role = 'assistant'; content = ''
        tool_calls = @(@{ id = $callId; type = 'function'; 'function' = @{ name = 'add'; arguments = $arguments } })
    }
    $toolResult = @{ role = 'tool'; tool_call_id = $callId; content = '42' }
    $answer = Invoke-OllamaChat $Port @{ model = $ModelName; stream = $false; max_tokens = 1024; messages = @($question, $echo, $toolResult); tools = $tools }
    $message = Get-ChatMessage $answer
    if ($answer.status -ne 200 -or $null -eq $message) {
        $out.tools.detail = 'the tool was called, but the follow-up request failed: ' + (Get-HttpProblem $answer)
        return $out
    }
    $final = [string](Get-Field $message 'content' '')
    if ($final -notmatch '42') {
        $out.tools.detail = 'the tool was called, but the answer does not use its result'
        return $out
    }
    $out.tools.ok = $true
    $out.tools.detail = 'called add(17, 25), received 42 and answered with it'
    return $out
}

# ---------------------------------------------------------------------------
# Addresses (pure)
# ---------------------------------------------------------------------------

function ConvertTo-IPv4Number([string]$Address) {
    if ($Address -notmatch $IPv4Pattern) { throw "Not an IPv4 address: $Address" }
    $number = [long]0
    foreach ($part in $Address.Split('.')) {
        $value = [int]$part
        if ($value -gt 255) { throw "Not an IPv4 address: $Address" }
        $number = ($number * 256) + $value
    }
    return $number
}

function ConvertFrom-IPv4Number([long]$Number) {
    $parts = @()
    for ($i = 0; $i -lt 4; $i++) {
        $parts = @([string]($Number % 256)) + $parts
        $Number = [long][math]::Floor($Number / 256)
    }
    return ($parts -join '.')
}

# The network an address with this prefix length belongs to:
# @{ first; last; cidr } with first/last as numbers.
function Get-SubnetRange([string]$Address, [int]$PrefixLength) {
    if ($PrefixLength -lt 8 -or $PrefixLength -gt 30) { throw "Unexpected prefix length for the WSL network: $PrefixLength" }
    $size = [long][math]::Pow(2, 32 - $PrefixLength)
    $number = ConvertTo-IPv4Number $Address
    $first = $number - ($number % $size)
    return @{ first = $first; last = ($first + $size - 1); cidr = ((ConvertFrom-IPv4Number $first) + '/' + $PrefixLength) }
}

# Every IPv4 address outside first..last, as firewall address ranges.
function Get-ComplementRanges([long]$First, [long]$Last) {
    $ranges = @()
    if ($First -gt 0) { $ranges += ('0.0.0.0-' + (ConvertFrom-IPv4Number ($First - 1))) }
    if ($Last -lt 4294967295) { $ranges += ((ConvertFrom-IPv4Number ($Last + 1)) + '-255.255.255.255') }
    return $ranges
}

# The two block rules. By remote address: everything outside the WSL network.
# By local address: every address of this PC except its WSL one, so that a LAN
# which later uses the old WSL range (Windows then moves WSL elsewhere) is not
# let in through the first rule's exemption. Both include all of IPv6.
function Get-BlockRemoteAddresses([string]$Gateway, [int]$PrefixLength) {
    $range = Get-SubnetRange $Gateway $PrefixLength
    return @(@(Get-ComplementRanges $range.first $range.last) + $AllIPv6)
}

function Get-BlockLocalAddresses([string]$Gateway) {
    $number = ConvertTo-IPv4Number $Gateway
    return @(@(Get-ComplementRanges $number $number) + $AllIPv6)
}

# "default via 172.30.96.1 dev eth0 ..." -> 172.30.96.1
function Get-DefaultGatewayFromRoute([string[]]$Lines) {
    foreach ($line in @($Lines)) {
        if ([string]$line -match '^\s*default\s+via\s+(\d{1,3}(\.\d{1,3}){3})\b') { return $Matches[1] }
    }
    return ''
}

# OLLAMA_HOST -> @{ host; port; scope }: scope 'default' (not set), 'loopback',
# 'all' (0.0.0.0 / ::) or 'other' (one specific address or name).
function ConvertFrom-OllamaHost([string]$Value) {
    $out = @{ host = ''; port = $DefaultOllamaPort; scope = 'default' }
    $text = ([string]$Value).Trim()
    if ($text -eq '') { return $out }
    $text = ($text -replace '^[A-Za-z]+://', '').TrimEnd('/')
    $name = $text
    if ($text -match '^\[([^\]]*)\](:(\d+))?$') {
        $name = $Matches[1]
        if ($Matches[3]) { $out.port = [int]$Matches[3] }
    }
    elseif ($text -match '^([^:]*):(\d+)$') {
        $name = $Matches[1]
        $out.port = [int]$Matches[2]
    }
    $out.host = $name
    if ($name -eq '' -or $name -eq 'localhost' -or $name -eq '::1' -or $name -match '^127\.') { $out.scope = 'loopback' }
    elseif ($name -eq '0.0.0.0' -or $name -eq '::') { $out.scope = 'all' }
    else { $out.scope = 'other' }
    return $out
}

# OLLAMA_HOST as the Ollama application sees it: the user variable, else the
# machine-wide one.
function Get-EffectiveOllamaHost {
    foreach ($scope in @('User', 'Machine')) {
        $value = [string][Environment]::GetEnvironmentVariable('OLLAMA_HOST', $scope)
        if ($value.Trim() -ne '') { return $value.Trim() }
    }
    return ''
}

# networkingMode from the [wsl2] section of .wslconfig text ('nat' when absent).
function Get-WslConfigNetworkingMode([string[]]$Lines) {
    $section = ''
    foreach ($line in @($Lines)) {
        $text = ([string]$line).Trim()
        if ($text -match '^\[(.+)\]$') { $section = $Matches[1].Trim().ToLower(); continue }
        if ($section -eq 'wsl2' -and $text -match '^networkingMode\s*=\s*([A-Za-z]+)') { return $Matches[1].ToLower() }
    }
    return 'nat'
}

# ---------------------------------------------------------------------------
# Cybertron settings, this guide's own state
# ---------------------------------------------------------------------------

# config.json of the launcher, or $null when Cybertron is not installed.
function Read-GridConfig {
    if (-not (Test-Path -LiteralPath $ConfigPath)) { return $null }
    try { $raw = (Get-Content -LiteralPath $ConfigPath -Raw) | ConvertFrom-Json }
    catch { Stop-Setup "The settings file $ConfigPath is damaged. Run Install-Cybertron.ps1 again." }
    $config = @{
        mode    = [string](Get-Field $raw 'mode' 'wsl')
        distro  = [string](Get-Field $raw 'distro' 'Cybertron')
        sshHost = [string](Get-Field $raw 'sshHost' '')
        address = [string](Get-Field $raw 'address' 'localhost')
        port    = [int](Get-Field $raw 'port' 7717)
    }
    if ($config.mode -ne 'wsl' -and $config.mode -ne 'ssh') { Stop-Setup "Unknown mode in $ConfigPath." }
    if ($config.distro -notmatch $NamePattern) { Stop-Setup "Invalid distribution name in $ConfigPath." }
    if ($config.address -notmatch '^[A-Za-z0-9._:-]+$') { Stop-Setup "Invalid address in $ConfigPath." }
    if ($config.port -lt 1 -or $config.port -gt 65535) { Stop-Setup "Invalid port in $ConfigPath." }
    return $config
}

function New-State {
    return @{
        version = 1; hostName = $LlmHostName; port = $DefaultOllamaPort; network = ''; distro = ''
        gateway = ''; prefix = 0; firewall = $false; firewallBlock = $false; firewallHyperV = $false
        ollamaHostChanged = $false; ollamaHostPrevious = ''
        model = ''; alias = ''; context = 0; providerId = 0; baseUrl = ''; scriptPath = $ScriptPath
    }
}

function Read-State {
    $state = New-State
    if (-not (Test-Path -LiteralPath $StatePath)) { return $state }
    try { $raw = (Get-Content -LiteralPath $StatePath -Raw) | ConvertFrom-Json }
    catch { return $state }
    foreach ($key in @($state.Keys)) {
        $value = Get-Field $raw $key $null
        if ($null -eq $value) { continue }
        if ($state[$key] -is [bool]) { $state[$key] = ConvertTo-Flag $value }
        elseif ($state[$key] -is [int]) { $state[$key] = [int]$value }
        else { $state[$key] = [string]$value }
    }
    $state.scriptPath = $ScriptPath
    if ($state.hostName -notmatch $LlmHostPattern) { $state.hostName = $LlmHostName }
    if ($state.gateway -ne '' -and $state.gateway -notmatch $IPv4Pattern) { $state.gateway = '' }
    return $state
}

function Save-State($State) {
    if (-not (Test-Path -LiteralPath $AppDir)) { [void](New-Item -ItemType Directory -Path $AppDir -Force) }
    [IO.File]::WriteAllText($StatePath, (ConvertTo-Json -InputObject $State -Depth 4), (New-Object Text.UTF8Encoding($false)))
}

# ---------------------------------------------------------------------------
# Reaching this PC from the distribution
# ---------------------------------------------------------------------------

# 'nat', 'mirrored', another word WSL reports, or '' when it does not say.
function Get-WslNetworkingMode([string]$Distro) {
    $result = Invoke-WslCaptured $Distro @('wslinfo', '--networking-mode')
    if ($result.Code -eq 0) {
        foreach ($line in @($result.Lines)) {
            $word = ([string]$line).Trim().ToLower()
            if ($word -match '^[a-z]+$') { return $word }
        }
    }
    return ''
}

function Read-WslConfigMode {
    $path = Join-Path $env:USERPROFILE '.wslconfig'
    if (-not (Test-Path -LiteralPath $path)) { return 'nat' }
    try { return (Get-WslConfigNetworkingMode @(Get-Content -LiteralPath $path)) }
    catch { return 'nat' }
}

# The addresses this PC has on the WSL virtual network (NAT mode).
function Get-WslHostAdapters {
    $found = @()
    try {
        foreach ($entry in @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction Stop)) {
            if ([string]$entry.InterfaceAlias -like 'vEthernet (WSL*') {
                $found += @{ alias = [string]$entry.InterfaceAlias; address = [string]$entry.IPAddress; prefix = [int]$entry.PrefixLength }
            }
        }
    }
    catch { $found = @() }
    return $found
}

function Find-WslHostAdapter($Adapters, [string]$Gateway) {
    foreach ($adapter in @($Adapters)) {
        # an empty list arrives here as $null, and @($null) holds one $null
        if ($null -eq $adapter) { continue }
        if ($adapter.address -eq $Gateway) { return $adapter }
    }
    return $null
}

function Get-DistroGateway([string]$Distro) {
    $route = Invoke-WslCaptured $Distro @('ip', '-4', 'route', 'show', 'default')
    if ($route.Code -ne 0) { return '' }
    return (Get-DefaultGatewayFromRoute $route.Lines)
}

# Points the fixed host name at $Address in /etc/hosts of the distribution
# (the old line is removed first). The same two commands are in
# Start-Cybertron.ps1, which repeats this at every start.
function Set-DistroHostName([string]$Distro, [string]$HostName, [string]$Address) {
    if ($HostName -notmatch $LlmHostPattern) { Stop-Setup "Invalid host name: $HostName" }
    if ($Address -notmatch $IPv4Pattern) { Stop-Setup "Invalid address: $Address" }
    $escaped = $HostName.Replace('.', '\.')
    [void](Invoke-WslCaptured $Distro @('sed', '-i', ('/[[:space:]]' + $escaped + '$/d'), '/etc/hosts'))
    [void](Invoke-WslCaptured $Distro @('sed', '-i', ('$s/$/\n' + $Address + '\t' + $HostName + '/'), '/etc/hosts'))
    $check = Invoke-WslCaptured $Distro @('getent', 'hosts', $HostName)
    return ($check.Code -eq 0 -and $check.Text -match [regex]::Escape($Address))
}

function Remove-DistroHostName([string]$Distro, [string]$HostName) {
    if ($HostName -notmatch $LlmHostPattern) { return }
    $escaped = $HostName.Replace('.', '\.')
    [void](Invoke-WslCaptured $Distro @('sed', '-i', ('/[[:space:]]' + $escaped + '$/d'), '/etc/hosts'))
}

# Asks Ollama for its version from inside the distribution (python is part of
# every Cybertron installation). The program text has no spaces or double
# quotes, so it passes through wsl.exe unchanged.
function Test-FromDistro([string]$Distro, [string]$Url) {
    $q = [string][char]39
    $program = '__import__(' + $q + 'urllib.request' + $q + ').request.urlopen(__import__(' + $q + 'sys' + $q + ').argv[1],timeout=8).read()'
    $result = Invoke-WslCaptured $Distro @('python3', '-c', $program, $Url)
    $reason = ''
    if ($result.Code -ne 0 -and @($result.Lines).Count -gt 0) { $reason = [string]$result.Lines[@($result.Lines).Count - 1] }
    return @{ ok = ($result.Code -eq 0); reason = $reason }
}

function Get-OllamaListenAddresses([int]$Port) {
    $found = @()
    try {
        foreach ($entry in @(Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction Stop)) { $found += [string]$entry.LocalAddress }
    }
    catch { $found = @() }
    return $found
}

# ---------------------------------------------------------------------------
# Windows firewall (the only part that needs administrator rights)
# ---------------------------------------------------------------------------

# What the rules were made for, kept in their description (the firewall shows
# addresses in other notations than the ones it was given).
function Get-RuleMarker([string]$Gateway, [int]$PrefixLength, [int]$Port) {
    return "cybertron-local-llm gateway=$Gateway prefix=$PrefixLength port=$Port"
}

# One firewall rule by name: @{ known; rule }. known = $false when the firewall
# could not be asked (rule = $null then says nothing).
function Get-OwnRule([string]$Name) {
    try { return @{ known = $true; rule = (Get-NetFirewallRule -Name $Name -ErrorAction Stop) } }
    catch {
        if (([string]$_.CategoryInfo.Category) -eq 'ObjectNotFound') { return @{ known = $true; rule = $null } }
        return @{ known = $false; rule = $null }
    }
}

# 'current', 'stale' (rules for another address), 'missing' or 'unknown'.
function Get-FirewallRuleState([string]$Gateway, [int]$PrefixLength, [int]$Port, [bool]$WantBlock) {
    $foundAllow = Get-OwnRule $RuleAllow
    $foundBlock = Get-OwnRule $RuleBlock
    $foundLocal = Get-OwnRule $RuleBlockLocal
    if (-not $foundAllow.known -or -not $foundBlock.known -or -not $foundLocal.known) { return 'unknown' }
    $allow = $foundAllow.rule
    if ($null -eq $allow) {
        if ($null -eq $foundBlock.rule -and $null -eq $foundLocal.rule) { return 'missing' }
        return 'stale'
    }
    $marker = Get-RuleMarker $Gateway $PrefixLength $Port
    if (([string]$allow.Description) -notlike ('*' + $marker + '*')) { return 'stale' }
    if (([string]$allow.Enabled) -ne 'True') { return 'stale' }
    if ($WantBlock) {
        foreach ($block in @($foundBlock.rule, $foundLocal.rule)) {
            if ($null -eq $block) { return 'stale' }
            if (([string]$block.Description) -notlike ('*' + $marker + '*') -or ([string]$block.Enabled) -ne 'True') { return 'stale' }
        }
    }
    return 'current'
}

# Is the Hyper-V firewall rule of this guide there? ($false when it cannot be
# read: the elevated step then makes it again.)
function Test-OwnHyperVRule {
    if ($null -eq (Get-Command 'Get-NetFirewallHyperVRule' -ErrorAction SilentlyContinue)) { return $false }
    try { return ($null -ne (Get-NetFirewallHyperVRule -Name $RuleHyperV -ErrorAction Stop)) }
    catch { return $false }
}

# Why rules made here would not be enforced, from profile objects as
# Get-NetFirewallProfile -PolicyStore ActiveStore gives them (Name, Enabled,
# AllowLocalFirewallRules): a profile that is off (that is also what a
# third-party firewall does when it takes over) or Group Policy ignoring local
# rules. '' = no problem found. Pure.
function Get-FirewallEnforcementProblem($Profiles) {
    $problems = @()
    $seen = 0
    foreach ($entry in @($Profiles)) {
        if ($null -eq $entry) { continue }
        $seen++
        $name = [string](Get-Field $entry 'Name' 'unknown')
        if (([string](Get-Field $entry 'Enabled' '')) -eq 'False') { $problems += "the Windows firewall is off for $name networks" }
        if (([string](Get-Field $entry 'AllowLocalFirewallRules' '')) -eq 'False') { $problems += "Group Policy makes the Windows firewall ignore rules made on this PC for $name networks" }
    }
    if ($seen -eq 0) { $problems += 'the Windows firewall reported no profiles' }
    return ($problems -join '; ')
}

# @{ known; text }: known = $false when the firewall could not be asked.
function Get-FirewallProblem {
    try { $profiles = @(Get-NetFirewallProfile -PolicyStore ActiveStore -ErrorAction Stop) }
    catch { return @{ known = $false; text = ('the state of the Windows firewall could not be read: ' + $_.Exception.Message) } }
    return @{ known = $true; text = (Get-FirewallEnforcementProblem $profiles) }
}

# Enabled inbound block rules for an Ollama program, from entries
# @{ name; program; action; direction; enabled }. Windows makes such rules when
# its "allow Ollama on these networks?" question is cancelled, and for every
# kind of network left unticked there. Pure.
function Select-OllamaBlockRules($Entries) {
    $names = @()
    foreach ($entry in @($Entries)) {
        if ($null -eq $entry) { continue }
        if ([string]$entry.action -ne 'Block' -or [string]$entry.direction -ne 'Inbound' -or [string]$entry.enabled -ne 'True') { continue }
        if ([string]$entry.program -notlike '*\ollama*.exe') { continue }
        $names += [string]$entry.name
    }
    return $names
}

function Get-OllamaBlockRules {
    $entries = @()
    try {
        foreach ($rule in @(Get-NetFirewallRule -Direction Inbound -Action Block -Enabled True -ErrorAction Stop)) {
            $filter = Get-NetFirewallApplicationFilter -AssociatedNetFirewallRule $rule -ErrorAction Stop
            $entries += @{
                name = ([string]$rule.DisplayName + ' (' + [string]$rule.Profile + ')'); program = [string]$filter.Program
                action = [string]$rule.Action; direction = [string]$rule.Direction; enabled = [string]$rule.Enabled
            }
        }
    }
    catch { return @() }
    return @(Select-OllamaBlockRules $entries)
}

# Does the Hyper-V firewall of WSL stop the distribution from connecting out?
# @{ known; outboundBlocked; loopbackOff }
function Get-HyperVFirewallState {
    $out = @{ known = $false; outboundBlocked = $false; loopbackOff = $false }
    if ($null -eq (Get-Command 'Get-NetFirewallHyperVVMSetting' -ErrorAction SilentlyContinue)) { return $out }
    try {
        $setting = Get-NetFirewallHyperVVMSetting -PolicyStore ActiveStore -Name $WslCreatorId -ErrorAction Stop
        if ($null -eq $setting) { return $out }
        $out.known = $true
        $out.outboundBlocked = (([string](Get-Field $setting 'DefaultOutboundAction' '')) -eq 'Block')
        $out.loopbackOff = (([string](Get-Field $setting 'LoopbackEnabled' '')) -eq 'False')
    }
    catch { $out.known = $false }
    return $out
}

function Remove-OwnFirewallRules {
    foreach ($name in @($RuleAllow, $RuleBlock, $RuleBlockLocal)) {
        if ($null -ne (Get-NetFirewallRule -Name $name -ErrorAction SilentlyContinue)) {
            Remove-NetFirewallRule -Name $name
            Write-Plain "Removed the firewall rule $name"
        }
    }
    if ($null -ne (Get-Command 'Get-NetFirewallHyperVRule' -ErrorAction SilentlyContinue)) {
        if ($null -ne (Get-NetFirewallHyperVRule -Name $RuleHyperV -ErrorAction SilentlyContinue)) {
            Remove-NetFirewallHyperVRule -Name $RuleHyperV
            Write-Plain "Removed the Hyper-V firewall rule $RuleHyperV"
        }
    }
}

# The administrator part. "add": allow TCP $Port from the WSL network to the
# WSL address of this PC, and (unless -FirewallNoBlock) block that port from
# every other address, so that no other rule can open Ollama to the LAN.
function Invoke-FirewallStep {
    if (-not (Test-IsAdmin)) { Stop-Setup 'The firewall step needs an administrator PowerShell.' }
    if ($FirewallStep -eq 'remove') {
        Remove-OwnFirewallRules
        return
    }
    if ($FirewallGateway -notmatch $IPv4Pattern) { Stop-Setup '-FirewallGateway must be an IPv4 address.' }
    if ($FirewallPort -lt 1) { Stop-Setup '-FirewallPort is missing.' }
    $range = Get-SubnetRange $FirewallGateway $FirewallPrefix
    $marker = Get-RuleMarker $FirewallGateway $FirewallPrefix $FirewallPort
    if (-not $FirewallNoBlock) {
        # The block rules are the barrier: refuse before anything is changed
        # when Windows would not enforce them.
        $problem = Get-FirewallProblem
        if ($problem.text -ne '') { Stop-Setup ('No firewall rule was changed: ' + $problem.text + '.') }
    }
    Remove-OwnFirewallRules
    [void](New-NetFirewallRule -Name $RuleAllow -DisplayName 'Cybertron local LLM: Ollama from WSL only' -Group $RuleGroup `
        -Description ('Made by Setup-LocalLLM.ps1. ' + $marker) -Direction Inbound -Action Allow -Protocol TCP `
        -LocalPort $FirewallPort -LocalAddress $FirewallGateway -RemoteAddress $range.cidr -Profile Any)
    Write-Plain "Added: allow TCP $FirewallPort from $($range.cidr) (WSL) to $FirewallGateway"
    if (-not $FirewallNoBlock) {
        $others = @(Get-BlockRemoteAddresses $FirewallGateway $FirewallPrefix)
        [void](New-NetFirewallRule -Name $RuleBlock -DisplayName 'Cybertron local LLM: Ollama closed to every other network' -Group $RuleGroup `
            -Description ('Made by Setup-LocalLLM.ps1. ' + $marker) -Direction Inbound -Action Block -Protocol TCP `
            -LocalPort $FirewallPort -RemoteAddress $others -Profile Any)
        Write-Plain "Added: block TCP $FirewallPort from every address outside $($range.cidr) (IPv6 included)"
        $locals = @(Get-BlockLocalAddresses $FirewallGateway)
        [void](New-NetFirewallRule -Name $RuleBlockLocal -DisplayName 'Cybertron local LLM: Ollama closed on every address but the WSL one' -Group $RuleGroup `
            -Description ('Made by Setup-LocalLLM.ps1. ' + $marker) -Direction Inbound -Action Block -Protocol TCP `
            -LocalPort $FirewallPort -LocalAddress $locals -Profile Any)
        Write-Plain "Added: block TCP $FirewallPort on every address of this PC except $FirewallGateway (IPv6 included)"
    }
    if ($FirewallHyperV) {
        [void](New-NetFirewallHyperVRule -Name $RuleHyperV -DisplayName 'Cybertron local LLM: WSL to Ollama on this PC' `
            -Direction Outbound -VMCreatorId $WslCreatorId -Protocol TCP -RemotePorts $FirewallPort -RemoteAddresses $FirewallGateway -Action Allow)
        Write-Plain "Added: Hyper-V firewall, allow WSL to connect to ${FirewallGateway}:$FirewallPort"
    }
}

function Get-FirewallStepArguments([string]$Step, [string]$Gateway, [int]$PrefixLength, [int]$Port, [bool]$Block, [bool]$HyperV) {
    $text = '-NoProfile -ExecutionPolicy Bypass -File "' + $ScriptPath + '" -FirewallStep ' + $Step
    if ($Step -eq 'add') {
        $text += ' -FirewallGateway ' + $Gateway + ' -FirewallPrefix ' + $PrefixLength + ' -FirewallPort ' + $Port
        if (-not $Block) { $text += ' -FirewallNoBlock' }
        if ($HyperV) { $text += ' -FirewallHyperV' }
    }
    return $text
}

# Runs the firewall step: here when this is an administrator session, else in
# an administrator window of its own (one UAC question), else not at all.
# Returns $true when it ran; the caller checks the result.
function Invoke-Elevated([string]$Arguments, [string]$Why) {
    if (Test-IsAdmin) {
        $own = Start-Process -FilePath $PowerShellExe -ArgumentList $Arguments -NoNewWindow -PassThru
        $null = $own.Handle
        $own.WaitForExit()
        return ($own.ExitCode -eq 0)
    }
    $manual = @(
        'This step needs administrator rights. To do it yourself, open "Windows PowerShell" with',
        '"Run as administrator" and run:',
        '',
        ('  powershell ' + $Arguments),
        '',
        'Then run this guide again.'
    ) -join "`n"
    if ($NoElevate) { Stop-Clean $manual }
    Write-Plain $Why
    Write-Plain 'That needs administrator rights: Windows will ask once ("User Account Control").'
    if (-not (Confirm-Step '   Open an administrator window for just this step?' $true)) { Stop-Clean $manual }
    # The administrator session does not see mapped network drives or subst
    # drives of this one: it runs a copy of this script from the local TEMP folder.
    $copy = Join-Path $env:TEMP ('cybertron-firewall-' + [Guid]::NewGuid().ToString('N') + '.ps1')
    try {
        Copy-Item -LiteralPath $ScriptPath -Destination $copy -Force
        $elevated = $Arguments.Replace(('"' + $ScriptPath + '"'), ('"' + $copy + '"'))
        $process = Start-Process -FilePath $PowerShellExe -ArgumentList $elevated -Verb RunAs -Wait -PassThru
        return ($process.ExitCode -eq 0)
    }
    catch {
        Stop-Clean ("The administrator window was not opened ($($_.Exception.Message)).`n`n" + $manual)
    }
    finally {
        Remove-Item -LiteralPath $copy -Force -ErrorAction SilentlyContinue
    }
}

# ---------------------------------------------------------------------------
# The Cybertron API
# ---------------------------------------------------------------------------

# @{ base; auth } of the running control server, or $null.
function Find-Grid($Config, [int]$Seconds) {
    $addresses = @($Config.address)
    if ($Config.address -eq 'localhost') { $addresses += '127.0.0.1' }
    $deadline = (Get-Date).AddSeconds($Seconds)
    do {
        foreach ($address in $addresses) {
            $base = 'http://' + $address + ':' + $Config.port
            $answer = Invoke-Http 'GET' ($base + '/api/auth') '' 3 $null
            if ($answer.status -eq 200 -and $null -ne $answer.json) { return @{ base = $base; auth = $answer.json } }
        }
        if ($Seconds -gt 0) { Start-Sleep -Milliseconds 700 }
    } while ((Get-Date) -lt $deadline)
    return $null
}

# Starts the Linux side the way the shortcut does (keep-alive, wait for the
# server) when it is not running yet.
function Start-Grid($Config) {
    $grid = Find-Grid $Config 0
    if ($null -ne $grid) { return $grid }
    $launcher = Join-Path $AppDir 'Start-Cybertron.ps1'
    if (Test-Path -LiteralPath $launcher) {
        Write-Note 'Cybertron is not running: starting it (without opening the window)'
        & $PowerShellExe -NoProfile -ExecutionPolicy Bypass -File $launcher -NoBrowser | Out-Null
    }
    return (Find-Grid $Config 20)
}

function Invoke-GridApi([string]$Base, [string]$Method, [string]$Path, $Body, [int]$TimeoutSeconds) {
    $text = ''
    if ($null -ne $Body) { $text = ConvertTo-JsonText $Body }
    return Invoke-Http $Method ($Base + $Path) $text $TimeoutSeconds @{ 'X-Cybertron' = '1' }
}

# The provider this guide made earlier: the remembered id when it still points
# at our address, else any provider with exactly our base URL.
function Find-OwnProvider($Providers, [int]$RememberedId, [string]$BaseUrl) {
    $byUrl = $null
    foreach ($provider in @($Providers)) {
        $url = ([string](Get-Field $provider 'base_url' '')).TrimEnd('/')
        if ($url -ine $BaseUrl) { continue }
        if ([int](Get-Field $provider 'id' 0) -eq $RememberedId) { return $provider }
        if ($null -eq $byUrl) { $byUrl = $provider }
    }
    return $byUrl
}

function Get-ProviderBaseUrl([string]$HostName, [int]$Port) {
    return 'http://' + $HostName + ':' + $Port + '/v1'
}

function Write-ProviderValues([string]$BaseUrl, [string]$ModelName, [int]$Context) {
    Write-Host "       Base URL:      $BaseUrl" -ForegroundColor White
    Write-Host "       Model:         $ModelName" -ForegroundColor White
    Write-Host "       Context size:  $Context" -ForegroundColor White
}

# Creates or updates the provider. Returns its id (0 = not registered).
function Register-Provider($Grid, $State, $Model, [string]$BaseUrl) {
    $listed = Invoke-GridApi $Grid.base 'GET' '/api/providers' $null 15
    if ($listed.status -ne 200) { Stop-Setup ('Cybertron did not list its providers: ' + (Get-HttpProblem $listed)) }
    $own = Find-OwnProvider (Get-Field $listed.json 'providers' @()) ([int]$State.providerId) $BaseUrl
    $values = @{
        base_url = $BaseUrl; model = [string]$State.alias; context_tokens = [int]$State.context
        max_output_tokens = [int](Get-Field $Model 'max_output_tokens' 2048); vision = (ConvertTo-Flag $Model.vision)
    }
    if ($null -ne $own) {
        $id = [int]$own.id
        $saved = Invoke-GridApi $Grid.base 'PUT' ('/api/providers/' + $id) $values 15
        if ($saved.status -ne 200) { Stop-Setup ('Cybertron did not accept the provider: ' + (Get-HttpProblem $saved)) }
        $ownName = [string](Get-Field $own 'name' $ProviderName)
        Write-Plain "Updated the existing provider '$ownName' (no second one was made)"
        return $id
    }
    $values.name = $ProviderName
    $values.protocol = 'openai'
    $values.verify_tls = $true
    $saved = Invoke-GridApi $Grid.base 'POST' '/api/providers' $values 15
    if ($saved.status -ne 201 -and $saved.status -ne 200) { Stop-Setup ('Cybertron did not accept the provider: ' + (Get-HttpProblem $saved)) }
    $id = [int](Get-Field $saved.json 'id' 0)
    Write-Plain "Created the provider '$ProviderName' in Cybertron"
    return $id
}

# Cybertron's own provider test (POST /api/providers/<id>/test): a reply and a
# tool call, made by the control server inside the distribution.
function Test-ProviderInGrid($Grid, [int]$ProviderId) {
    $tested = Invoke-GridApi $Grid.base 'POST' ('/api/providers/' + $ProviderId + '/test') $null 900
    if ($tested.status -ne 200 -or $null -eq $tested.json) {
        return @{ ok = $false; toolsOk = $false; detail = (Get-HttpProblem $tested); latency = 0 }
    }
    return @{
        ok      = (ConvertTo-Flag (Get-Field $tested.json 'ok' $false))
        toolsOk = (ConvertTo-Flag (Get-Field $tested.json 'tools_ok' $false))
        detail  = [string](Get-Field $tested.json 'detail' '')
        latency = [int](Get-Field $tested.json 'latency_ms' 0)
    }
}

function Write-Verdict([string]$What, [bool]$Ok, [string]$Detail) {
    if ($Ok) { Write-Host ("   PASS  $What - $Detail") -ForegroundColor Green }
    else { Write-Host ("   FAIL  $What - $Detail") -ForegroundColor Red }
}

# ---------------------------------------------------------------------------
# The steps
# ---------------------------------------------------------------------------

# Hardware + recommendation. Returns @{ hardware; usableGb; tier; model }.
function Select-Model($Table) {
    Write-Step 'Looking at this PC'
    $hardware = Get-Hardware
    Write-Hardware $hardware
    $memoryGb = 0.0
    if ($null -ne $hardware.gpu) { $memoryGb = [double]$hardware.gpu.memoryGb }
    if ($GpuMemoryGb -gt 0) {
        $memoryGb = $GpuMemoryGb
        Write-Note ("Using -GpuMemoryGb: " + (Format-Gb $memoryGb) + ' of GPU memory')
    }
    $usable = Get-UsableGpuGb $memoryGb ([double](Get-Field $Table 'desktop_reserve_gb' 1.0))
    $tier = Select-ModelTier $Table $usable

    Write-Step 'Recommendation'
    if ($memoryGb -gt 0) { Write-Plain ('Usable for a model: about ' + (Format-Gb $usable) + ' of GPU memory (the rest is left to Windows).') }
    elseif ($null -ne $hardware.gpu) { Write-Plain "The memory size of $($hardware.gpu.name) could not be read: say it with -GpuMemoryGb <GB>. Until then the processor class is assumed." }
    else { Write-Plain 'No graphics card with its own memory was found: a model would run on the processor.' }
    Write-Plain ("Class: $($tier.label). $($tier.summary)")
    if ($null -ne $hardware.gpu -and $hardware.gpu.vendor -ne 'NVIDIA') {
        Write-Note 'Ollama supports many, not all, AMD and Intel cards. The test at the end shows whether the model really runs on the card.'
    }
    $belowFloor = ConvertTo-Flag (Get-Field $tier 'below_floor' $false)
    if ($belowFloor) {
        Write-Host ''
        Write-Warning ([string](Get-Field $Table.floor 'message' 'This PC is below what local models need for agent work.'))
    }
    $minRam = [double](Get-Field $tier 'min_ram_gb' 0)
    if ($minRam -gt 0 -and $hardware.ramGb -gt 0 -and $hardware.ramGb -lt $minRam) {
        Write-Warning ("This PC has " + (Format-Gb $hardware.ramGb) + " of memory; running a model on the processor needs about " + (Format-Gb $minRam) + '.')
    }
    Write-Host ''
    $models = @($tier.models)
    for ($i = 0; $i -lt $models.Count; $i++) { Write-Model $models[$i] (([string]($i + 1)) + ') ') }
    Write-Note ("(model table checked against the Ollama library on $([string](Get-Field $Table 'checked' 'an unknown date')))")

    $chosen = $null
    if ($Model -ne '') {
        if ($Model -notmatch $ModelPattern) { Stop-Setup "-Model '$Model' is not a valid Ollama model tag." }
        $chosen = Find-TableModel $Table $tier $Model
        if ($null -eq $chosen) {
            $chosen = New-CustomModel $Model
            Write-Warning "$Model is not in the model table: whether it can call tools is only known after the test."
        }
        elseif ([double]$chosen.est_memory_gb -gt ($usable + 0.25) -and $memoryGb -gt 0) {
            Write-Warning ("$Model needs about " + (Format-Gb ([double]$chosen.est_memory_gb)) + ' with its context; part of it will run on the processor and it will be slow.')
        }
    }
    elseif ($DryRun -or $Yes) {
        $chosen = $models[0]
        if ($belowFloor -and $Yes) { Write-Note '(-Yes: continuing below the recommended minimum)' }
    }
    else {
        if ($belowFloor -and -not (Confirm-Step '   Set a local model up anyway?' $false)) {
            Stop-Clean 'Nothing was changed. Add a cloud or company provider in Cybertron: Settings > LLM Providers.'
        }
        $answer = ''
        try { $answer = ([string](Read-Host "   Which model? [1-$($models.Count), Enter = 1]")).Trim() } catch { $answer = '' }
        $number = 1
        if ($answer -ne '' -and -not [int]::TryParse($answer, [ref]$number)) { Stop-Setup "'$answer' is not one of the numbers." }
        if ($number -lt 1 -or $number -gt $models.Count) { Stop-Setup "'$answer' is not one of the numbers." }
        $chosen = $models[$number - 1]
    }
    return @{ hardware = $hardware; usableGb = $usable; tier = $tier; model = $chosen }
}

function Get-ModelContext($ChosenModel) {
    if ($ContextTokens -gt 0) { return $ContextTokens }
    return [int](Get-Field $ChosenModel 'context_tokens' 8192)
}

# Ollama present and answering. Returns the path of ollama.exe.
function Initialize-Ollama($Table, [int]$Port) {
    Write-Step 'Ollama'
    $exe = Find-Ollama
    if ($exe -eq '') {
        Install-Ollama $Table
        $exe = Find-Ollama
        if ($exe -eq '') { Stop-Clean 'Ollama was installed, but this window does not see it yet. Close this window, open a new one and run this guide again.' }
    }
    $version = Get-OllamaApiVersion $Port
    if ($version -eq '') {
        Write-Note 'Ollama is installed but not running: starting it'
        Start-OllamaApp $exe ''
        $version = Wait-OllamaApi $Port 60
    }
    if ($version -eq '') { Stop-Setup "Ollama does not answer on 127.0.0.1:$Port. Start Ollama from the Start menu and run this guide again." }
    Write-Plain "Ollama $version at $exe"
    return $exe
}

# Download (when missing), check for tool support, create the alias model.
function Install-Model([string]$OllamaExe, [int]$Port, $Chosen, $Hardware, [string]$Alias, [int]$Context) {
    Write-Step ("Model " + $Chosen.tag)
    $installed = @(Get-OllamaModels $Port)
    if (Test-ModelInstalled $installed ([string]$Chosen.tag)) {
        Write-Plain 'Already downloaded'
    }
    else {
        $size = [double]$Chosen.download_gb
        if ($size -gt 0 -and $Hardware.diskFreeGb -ge 0 -and $Hardware.diskFreeGb -lt ($size + 2)) {
            Stop-Clean (@(
                ("Not enough disk space: the model is " + (Format-Gb $size) + ' and ' + (Format-Gb $Hardware.diskFreeGb) + " are free in $($Hardware.modelsDir)."),
                'Free some space, or move the model folder of Ollama to another drive (user environment variable',
                'OLLAMA_MODELS, then quit and start Ollama), and run this guide again.'
            ) -join "`n")
        }
        if ($size -gt 0) { Write-Plain ('Downloading ' + (Format-Gb $size) + ' with: ollama pull ' + $Chosen.tag) }
        else { Write-Plain ('Downloading with: ollama pull ' + $Chosen.tag) }
        if (-not (Confirm-Step '   Download it now?' $true)) { Stop-Clean 'The model was not downloaded. Nothing else was changed.' }
        $code = Invoke-Streamed $OllamaExe @('pull', [string]$Chosen.tag)
        if ($code -ne 0) { Stop-Setup "ollama pull ended with exit code $code (see above). Check the model name and the internet connection." }
    }
    $support = Get-ModelToolSupport $Port ([string]$Chosen.tag)
    if ($support -eq 'no') {
        Stop-Setup "Ollama says that $($Chosen.tag) cannot call tools. Cybertron programs cannot work with it: choose another model."
    }
    if ($support -eq 'yes') { Write-Plain 'Ollama confirms: this model can call tools' }

    # The OpenAI-compatible API cannot set the context window per request; a
    # model that only adds "PARAMETER num_ctx" to the downloaded one can.
    $modelfile = Join-Path $env:TEMP ('cybertron-modelfile-' + [Guid]::NewGuid().ToString('N') + '.txt')
    try {
        [IO.File]::WriteAllText($modelfile, ("FROM " + $Chosen.tag + "`nPARAMETER num_ctx " + $Context + "`n"), (New-Object Text.ASCIIEncoding))
        $created = Invoke-Captured $OllamaExe @('create', $Alias, '-f', $modelfile)
        if ($created.Code -ne 0) { Stop-Setup ("ollama create $Alias failed: " + $created.Text) }
    }
    finally {
        Remove-Item -LiteralPath $modelfile -Force -ErrorAction SilentlyContinue
    }
    Write-Plain "Alias model $Alias = $($Chosen.tag) with a context window of $Context tokens (no second download)"
}

function Test-LocalStep([string]$OllamaExe, [int]$Port, [string]$Alias) {
    Write-Step 'Testing the model on this PC'
    Write-Note 'Loading a model for the first time can take a few minutes.'
    $test = Test-ModelLocally $Port $Alias
    Write-Verdict 'reply' $test.chat.ok $test.chat.detail
    if (-not $test.chat.ok) { Stop-Setup 'The model does not answer on this PC. Check "ollama ps" and %LOCALAPPDATA%\Ollama\server.log.' }
    Write-Verdict 'tool call round trip' $test.tools.ok $test.tools.detail
    $loaded = Invoke-Captured $OllamaExe @('ps')
    if ($loaded.Code -eq 0 -and @($loaded.Lines).Count -gt 1) {
        Write-Note 'What Ollama loaded ("ollama ps"): PROCESSOR should say 100% GPU'
        foreach ($line in @($loaded.Lines)) { Write-Plain ('  ' + $line) }
        if ($loaded.Text -match '\d+%\s*/\s*\d+%\s*CPU/GPU|100%\s*CPU') {
            Write-Warning 'The model does not fit the graphics card completely: part of it runs on the processor, which is much slower. A smaller model or context would fit.'
        }
    }
    if (-not $test.tools.ok) {
        Write-Warning 'Cybertron programs work through tool calls. With this result the programs will not work reliably.'
        if (-not (Confirm-Step '   Continue anyway?' $false)) { Stop-Clean 'Stopped after the model test. Run the guide again with another model (-Model <tag>).' }
    }
}

# Undoes this guide's OLLAMA_HOST=0.0.0.0 at once (variable and running
# Ollama), for when the rules that keep other networks out are not in place.
function Close-OllamaAgain($State, [string]$OllamaExe) {
    $current = [string][Environment]::GetEnvironmentVariable('OLLAMA_HOST', 'User')
    if ((ConvertFrom-OllamaHost $current).scope -ne 'all') { return $false }
    $previous = [string]$State.ollamaHostPrevious
    if ($previous -eq '') { [Environment]::SetEnvironmentVariable('OLLAMA_HOST', $null, 'User') }
    else { [Environment]::SetEnvironmentVariable('OLLAMA_HOST', $previous, 'User') }
    $State.ollamaHostChanged = $false
    Save-State $State
    Stop-OllamaApp
    Remove-Item Env:\OLLAMA_HOST -ErrorAction SilentlyContinue
    Start-OllamaApp $OllamaExe $previous
    return $true
}

# NAT: firewall first, then the listen address of Ollama. Returns the address
# of this PC as the distribution sees it.
function Enable-NatAccess($Config, $State, [string]$OllamaExe) {
    $gateway = Get-DistroGateway $Config.distro
    if ($gateway -eq '') { Stop-Setup "Could not read the default route inside $($Config.distro)." }
    $adapter = Find-WslHostAdapter (Get-WslHostAdapters) $gateway
    if ($null -eq $adapter) {
        Stop-Clean (@(
            "The distribution reaches this PC at $gateway, but that is not an address of the WSL network adapter",
            '("vEthernet (WSL...)") of this PC. This guide only opens Ollama towards that adapter, so nothing was changed.',
            'A VPN, a bridged WSL network or a custom setup can cause this; see "Local LLM" in windows\README.md for the manual way.'
        ) -join "`n")
    }
    $range = Get-SubnetRange $gateway $adapter.prefix
    Write-Plain "WSL network (NAT): this PC is $gateway, the distribution is in $($range.cidr)"

    $userValue = [string][Environment]::GetEnvironmentVariable('OLLAMA_HOST', 'User')
    $effective = Get-EffectiveOllamaHost
    $bind = ConvertFrom-OllamaHost $effective
    $port = [int]$bind.port
    $needChange = ($bind.scope -eq 'default' -or $bind.scope -eq 'loopback')
    $block = $true
    if ($bind.scope -eq 'other' -and $bind.host -ne $gateway) {
        Stop-Clean "OLLAMA_HOST is set to '$effective': Ollama listens on one address that the distribution cannot reach. Remove that variable (or set it to 0.0.0.0) and run this guide again."
    }
    if (-not $needChange -and -not $State.ollamaHostChanged) {
        # The user opened Ollama before this guide existed: their firewall
        # rules decide who reaches it, and a block rule could cut off what
        # they set up on purpose.
        $block = $false
        Write-Warning "OLLAMA_HOST is already '$effective' (not set by this guide): whether other computers reach Ollama depends on your own firewall rules. This guide only adds the rule for WSL."
    }

    if ($block) {
        # Ollama is opened only behind rules that Windows really enforces.
        $problem = Get-FirewallProblem
        if (-not $problem.known) { Write-Warning ($problem.text + ' (the administrator step checks it again)') }
        elseif ($problem.text -ne '') {
            Stop-Clean (@(
                "Ollama would be protected by Windows firewall rules, but $($problem.text).",
                'Nothing was changed. Switch the Windows firewall on for all networks (or ask whoever manages this PC), then run this guide again.',
                'If this guide opened Ollama earlier, run it with -Remove until then.'
            ) -join "`n")
        }
    }

    $hyper = Get-HyperVFirewallState
    $needHyperV = ($hyper.known -and $hyper.outboundBlocked)
    $ruleState = Get-FirewallRuleState $gateway $adapter.prefix $port $block
    # (the Hyper-V default stays "block" after the guide's own rule is added)
    if ($ruleState -eq 'current' -and (-not $needHyperV -or (Test-OwnHyperVRule))) {
        Write-Plain 'Firewall rules: already in place'
    }
    else {
        $why = "Three firewall rules are needed: allow TCP $port only from the WSL network ($($range.cidr)) to $gateway, and block it from everywhere else."
        if (-not $block) { $why = "One firewall rule is needed: allow TCP $port from the WSL network ($($range.cidr)) to $gateway." }
        $arguments = Get-FirewallStepArguments 'add' $gateway $adapter.prefix $port $block $needHyperV
        $ran = Invoke-Elevated $arguments $why
        $after = Get-FirewallRuleState $gateway $adapter.prefix $port $block
        if ($after -ne 'current' -and -not ($after -eq 'unknown' -and $ran)) {
            $text = 'The firewall rules were not created (see the administrator window).'
            # An earlier run may have made Ollama listen on all addresses, and
            # the rules that keep other networks out may be gone now.
            if ($block -and $State.ollamaHostChanged -and (Close-OllamaAgain $State $OllamaExe)) {
                $text += ' Ollama was set back to 127.0.0.1 (this guide had opened it earlier). Run this guide again to retry.'
            }
            else { $text += ' Ollama was left as it was.' }
            Stop-Setup $text
        }
        Write-Plain 'Firewall rules: created'
    }
    $State.gateway = $gateway
    $State.prefix = [int]$adapter.prefix
    $State.port = $port
    $State.firewall = $true
    $State.firewallBlock = $block
    $State.firewallHyperV = $needHyperV
    Save-State $State

    # (an empty list means Windows did not say: the test from inside the
    # distribution below is what counts then)
    $listening = @(Get-OllamaListenAddresses $port)
    $open = (@($listening).Count -eq 0 -or $listening -contains '0.0.0.0' -or $listening -contains '::' -or $listening -contains $gateway)
    $restarted = $false
    if ($needChange) {
        $value = '0.0.0.0'
        if ($port -ne $DefaultOllamaPort) { $value = '0.0.0.0:' + $port }
        Write-Plain 'Ollama listens on 127.0.0.1 only, which the distribution cannot reach in this WSL network mode.'
        Write-Plain "It has to listen on all addresses (user environment variable OLLAMA_HOST=$value); the firewall rules above keep every network except WSL out."
        if (-not (Confirm-Step '   Set OLLAMA_HOST and restart Ollama now (running chats in Ollama are interrupted)?' $true)) {
            Stop-Clean 'OLLAMA_HOST was not changed. The firewall rules stay (remove them with -Remove). Run this guide again to continue.'
        }
        if ($block) {
            Write-Note 'If Windows now asks whether Ollama may communicate on networks: tick BOTH "Private networks" and "Public networks", then Allow.'
            Write-Note 'The WSL network counts as public, and Windows blocks Ollama on every kind of network left unticked (Cancel blocks it too).'
            Write-Note 'The block rules above still keep every network except WSL away from the Ollama port: in Windows a block wins over any allow.'
        }
        $State.ollamaHostPrevious = $userValue
        $State.ollamaHostChanged = $true
        Save-State $State
        [Environment]::SetEnvironmentVariable('OLLAMA_HOST', $value, 'User')
        Stop-OllamaApp
        Start-OllamaApp $OllamaExe $value
        $restarted = $true
    }
    elseif (-not $open) {
        Write-Plain 'OLLAMA_HOST is set, but the running Ollama still listens on 127.0.0.1 only: it has to be restarted.'
        if (-not (Confirm-Step '   Restart Ollama now (running chats in Ollama are interrupted)?' $true)) {
            Stop-Clean 'Ollama was not restarted. Quit it (icon next to the clock > Quit), start it again and run this guide again.'
        }
        Stop-OllamaApp
        Start-OllamaApp $OllamaExe $effective
        $restarted = $true
    }
    if ($restarted) {
        if ((Wait-OllamaApi $port 60) -eq '') { Stop-Setup 'Ollama did not come back after the restart. Start it from the Start menu and run this guide again.' }
        $listening = @(Get-OllamaListenAddresses $port)
        if (@($listening).Count -gt 0 -and -not ($listening -contains '0.0.0.0' -or $listening -contains '::' -or $listening -contains $gateway)) {
            Stop-Clean 'Ollama still listens on 127.0.0.1 only. Quit it completely (icon next to the clock > Quit), start it from the Start menu and run this guide again.'
        }
        Write-Plain 'Ollama restarted and listening for WSL'
    }
    return $gateway
}

# Makes Ollama reachable from the distribution under the fixed name.
function Enable-Access($Config, $State, [string]$OllamaExe) {
    Write-Step 'Making Ollama reachable from Cybertron (from WSL only)'
    $network = Get-WslNetworkingMode $Config.distro
    if ($network -eq '') { $network = Read-WslConfigMode }
    $address = ''
    if ($network -eq 'mirrored') {
        Write-Plain 'WSL network: mirrored. The distribution reaches this PC at 127.0.0.1; Ollama keeps listening on 127.0.0.1 only.'
        Write-Note 'No firewall rule and no OLLAMA_HOST setting are needed.'
        $hyper = Get-HyperVFirewallState
        if ($hyper.known -and $hyper.loopbackOff) {
            Write-Warning (@(
                'The Hyper-V firewall setting "LoopbackEnabled" of WSL is off on this PC, so WSL cannot reach services on 127.0.0.1.',
                "An administrator can switch it on with:  Set-NetFirewallHyperVVMSetting -Name '$WslCreatorId' -LoopbackEnabled True"
            ) -join "`n")
        }
        $address = '127.0.0.1'
    }
    elseif ($network -eq 'nat') {
        $address = Enable-NatAccess $Config $State $OllamaExe
    }
    else {
        Stop-Clean (@(
            "WSL uses the networking mode '$network', which this guide does not set up automatically.",
            'The model is installed and tested. To connect it by hand, see "Local LLM" in windows\README.md.'
        ) -join "`n")
    }
    $State.network = $network
    $State.distro = [string]$Config.distro
    $State.hostName = $LlmHostName
    Save-State $State
    if (-not (Set-DistroHostName $Config.distro $LlmHostName $address)) {
        Stop-Setup "Could not write the host name $LlmHostName into /etc/hosts of $($Config.distro)."
    }
    Write-Plain "Inside $($Config.distro): $LlmHostName -> $address (refreshed by the launcher at every start)"
    $url = 'http://' + $LlmHostName + ':' + $State.port + '/api/version'
    $reach = Test-FromDistro $Config.distro $url
    if (-not $reach.ok) {
        $lines = @(
            "The distribution cannot reach Ollama at $url ($($reach.reason)).",
            'Check that Ollama is running, and that no other security software blocks the WSL network.'
        )
        $blocking = @(Get-OllamaBlockRules)
        if ($blocking.Count -gt 0) {
            $lines += 'These Windows firewall rules block Ollama (Windows made them when it asked about networks). Delete them in'
            $lines += '"Windows Defender Firewall with Advanced Security" > Inbound Rules, then run this guide again:'
            foreach ($name in $blocking) { $lines += ('  - ' + $name) }
        }
        else {
            $lines += 'If Windows asked whether Ollama may communicate on networks and a kind of network was left unticked (or the'
            $lines += 'answer was Cancel), Windows made a block rule for ollama.exe: delete it in'
            $lines += '"Windows Defender Firewall with Advanced Security" > Inbound Rules.'
        }
        Stop-Setup ($lines -join "`n")
    }
    if ([int]$State.port -ne $DefaultOllamaPort) {
        Write-Warning "Ollama uses port $($State.port): the Cybertron firewall keeps programs away from port $DefaultOllamaPort only, so programs with internet access can reach this Ollama."
    }
    Write-Plain 'Reachable from inside the distribution'
}

function Write-SshHelp($Config, $State) {
    Write-Step 'Connecting it to Cybertron (VM installation: by hand)'
    $lines = @(
        "Cybertron runs in a VM or on another machine ($($Config.sshHost)). Ollama and the model on this PC are ready and",
        'tested, but the connection between the two is not set up automatically: this guide cannot know which',
        'network the VM is on, and will not open Ollama to a network it cannot identify. What is left:',
        '',
        '  1. Let Ollama listen beyond 127.0.0.1: user environment variable OLLAMA_HOST=0.0.0.0, then quit and',
        '     start Ollama.',
        '  2. Allow ONLY the VM in the Windows firewall (administrator PowerShell; replace <VM address>):',
        "       New-NetFirewallRule -DisplayName 'Ollama from the Cybertron VM' -Direction Inbound -Action Allow -Protocol TCP -LocalPort $($State.port) -RemoteAddress <VM address>",
        '     Do not answer "Allow" if Windows asks whether Ollama may be reached from all networks.',
        '  3. In Cybertron: Settings > LLM Providers > Local, with these values (the address is the one this PC',
        '     has on the network it shares with the VM), then press TEST:'
    )
    foreach ($line in $lines) { Write-Plain $line }
    Write-ProviderValues ('http://<address of this PC>:' + $State.port + '/v1') ([string]$State.alias) ([int]$State.context)
}

function Connect-Provider($Config, $State, $Chosen) {
    Write-Step 'Registering the provider in Cybertron'
    $baseUrl = Get-ProviderBaseUrl $LlmHostName ([int]$State.port)
    $State.baseUrl = $baseUrl
    Save-State $State
    $grid = Start-Grid $Config
    if ($null -eq $grid) {
        Write-Warning 'Cybertron does not answer, so the provider could not be registered. Start Cybertron and run this guide again, or add it yourself (Settings > LLM Providers > Local):'
        Write-ProviderValues $baseUrl ([string]$State.alias) ([int]$State.context)
        return 'manual'
    }
    if (([string](Get-Field $grid.auth 'auth' 'password')) -ne 'none') {
        Write-Plain 'This Cybertron has a password login. This guide does not ask for passwords: add the provider yourself.'
        Write-Plain 'Open Cybertron, Settings > LLM Providers > Local, paste these three values, save and press TEST:'
        Write-ProviderValues $baseUrl ([string]$State.alias) ([int]$State.context)
        return 'manual'
    }
    $id = Register-Provider $grid $State $Chosen $baseUrl
    $State.providerId = $id
    Save-State $State
    if ($id -le 0) { return 'failed' }

    Write-Step 'Testing through Cybertron (from inside the distribution)'
    $test = Test-ProviderInGrid $grid $id
    Write-Verdict 'reply' $test.ok ("$($test.latency) ms: " + $test.detail)
    if ($test.ok) {
        $toolDetail = 'the model made the requested tool call'
        if (-not $test.toolsOk) { $toolDetail = 'no tool call came back (see the reply above); programs need tool calls' }
        Write-Verdict 'tool call' $test.toolsOk $toolDetail
    }
    else { Write-Verdict 'tool call' $false 'not tested: the reply failed' }
    if ($test.ok -and $test.toolsOk) { return 'passed' }
    return 'failed'
}

function Write-Summary($State, [string]$Outcome) {
    Write-Host ''
    Write-Host '==============================================================' -ForegroundColor Cyan
    if ($Outcome -eq 'passed') { Write-Host ' The local LLM is connected to Cybertron and passed its tests' -ForegroundColor Cyan }
    elseif ($Outcome -eq 'failed') { Write-Host ' The local LLM is set up, but the test through Cybertron FAILED (see above)' -ForegroundColor Red }
    else { Write-Host ' The local LLM is ready; add the provider in Cybertron yourself (see above)' -ForegroundColor Yellow }
    Write-Host '==============================================================' -ForegroundColor Cyan
    Write-Host "  Model:        $($State.alias)  (= $($State.model), context $($State.context) tokens)"
    if ($State.baseUrl -ne '') { Write-Host "  Provider:     $ProviderName, $($State.baseUrl)" }
    Write-Host '  Use it:       in Cybertron, pick this provider for a program (or make it the default).'
    Write-Host '  Changed on this PC:'
    Write-Host "                - model files in the Ollama model folder, and the alias model $($State.alias)"
    if ($State.firewall) {
        $rules = $RuleAllow
        if ($State.firewallBlock) { $rules = $RuleAllow + ', ' + $RuleBlock + ' and ' + $RuleBlockLocal }
        Write-Host "                - Windows firewall rules: $rules"
    }
    if ($State.ollamaHostChanged) { Write-Host '                - user environment variable OLLAMA_HOST (Ollama also listens for WSL; the firewall keeps other networks out)' }
    if ($State.distro -ne '') { Write-Host "                - one line in /etc/hosts of $($State.distro): $($State.hostName)" }
    Write-Host "                - $StatePath"
    Write-Host '  Undo:         Setup-LocalLLM.ps1 -Remove'
    Write-Host ''
}

function Invoke-DryRun($Table, $Selection, $Config) {
    $chosen = $Selection.model
    Write-Step 'What the guide would do (-DryRun: nothing was changed)'
    $exe = Find-Ollama
    if ($exe -eq '') { Write-Plain ('Ollama: not installed. Would offer:  winget ' + ((Get-WingetCommand ([string](Get-Field $Table.ollama 'winget_id' 'Ollama.Ollama'))) -join ' ')) }
    else {
        $version = Get-OllamaApiVersion $DefaultOllamaPort
        if ($version -eq '') { $version = 'not running' }
        Write-Plain "Ollama: installed at $exe ($version)"
    }
    Write-Plain ("Model:  $($chosen.tag) with a context window of " + (Get-ModelContext $chosen) + ' tokens, as ' + (ConvertTo-AliasName ([string]$chosen.tag)))
    if ([double]$chosen.download_gb -gt 0 -and $Selection.hardware.diskFreeGb -ge 0 -and $Selection.hardware.diskFreeGb -lt ([double]$chosen.download_gb + 2)) {
        Write-Warning ('Not enough free disk space for this model (' + (Format-Gb $Selection.hardware.diskFreeGb) + ' free).')
    }
    if ($null -eq $Config) {
        Write-Plain 'Cybertron: not installed on this PC (no settings found). Install it first: Install-Cybertron.ps1'
        return
    }
    if ($Config.mode -eq 'ssh') {
        Write-Plain "Cybertron: in a VM ($($Config.sshHost)). Ollama and the model would be set up; the connection is explained, not automated."
        return
    }
    $network = Read-WslConfigMode
    if ($network -eq 'mirrored') {
        Write-Plain 'Network: WSL mirrored mode (.wslconfig). No firewall rule or OLLAMA_HOST change needed.'
    }
    else {
        Write-Plain 'Network: WSL NAT mode. Would add three firewall rules (administrator rights: allow TCP 11434 from the WSL'
        Write-Plain '         network only, block it from everywhere else), then set OLLAMA_HOST=0.0.0.0 and restart Ollama.'
    }
    Write-Plain "Name:    $LlmHostName in /etc/hosts of $($Config.distro), refreshed by the launcher at every start"
    Write-Plain ("Provider: '$ProviderName' with base URL " + (Get-ProviderBaseUrl $LlmHostName $DefaultOllamaPort) + ', then the provider test of Cybertron')
}

function Invoke-Remove {
    Write-Host 'CYBERTRON local LLM: undo' -ForegroundColor Cyan
    $state = Read-State
    $config = Read-GridConfig

    Write-Step 'Provider in Cybertron'
    $baseUrl = [string]$state.baseUrl
    if ($baseUrl -eq '') { $baseUrl = Get-ProviderBaseUrl $LlmHostName ([int]$state.port) }
    $grid = $null
    if ($null -ne $config) { $grid = Find-Grid $config 0 }
    if ($null -eq $grid) {
        Write-Plain "Cybertron is not running (or not installed): delete the provider with the base URL $baseUrl yourself in Settings > LLM Providers, if it is still there."
    }
    elseif (([string](Get-Field $grid.auth 'auth' 'password')) -ne 'none') {
        Write-Plain "This Cybertron has a password login: delete the provider with the base URL $baseUrl yourself in Settings > LLM Providers."
    }
    else {
        $listed = Invoke-GridApi $grid.base 'GET' '/api/providers' $null 15
        $own = Find-OwnProvider (Get-Field $listed.json 'providers' @()) ([int]$state.providerId) $baseUrl
        $ownName = [string](Get-Field $own 'name' '')
        if ($null -eq $own) { Write-Plain 'No provider of this guide is registered' }
        elseif (Confirm-Step "   Delete the provider '$ownName' from Cybertron (programs that use it are left without a provider)?" $true) {
            $deleted = Invoke-GridApi $grid.base 'DELETE' ('/api/providers/' + [int]$own.id) $null 15
            if ($deleted.status -eq 200) { Write-Plain 'Provider deleted' }
            else { Write-Warning ('The provider was not deleted: ' + (Get-HttpProblem $deleted)) }
        }
        else { Write-Plain 'Provider kept' }
    }

    if ($null -ne $config -and $config.mode -eq 'wsl' -and (Get-Command 'wsl.exe' -ErrorAction SilentlyContinue)) {
        Write-Step 'Host name in the distribution'
        Remove-DistroHostName $config.distro ([string]$state.hostName)
        Write-Plain "Removed $($state.hostName) from /etc/hosts of $($config.distro)"
    }

    Write-Step 'OLLAMA_HOST'
    $restartPending = $false
    $current = [string][Environment]::GetEnvironmentVariable('OLLAMA_HOST', 'User')
    if ($state.ollamaHostChanged -and (ConvertFrom-OllamaHost $current).scope -eq 'all') {
        $previous = [string]$state.ollamaHostPrevious
        if ($previous -eq '') {
            [Environment]::SetEnvironmentVariable('OLLAMA_HOST', $null, 'User')
            Write-Plain 'Removed the user environment variable OLLAMA_HOST: Ollama listens on 127.0.0.1 only again'
        }
        else {
            [Environment]::SetEnvironmentVariable('OLLAMA_HOST', $previous, 'User')
            Write-Plain "Set OLLAMA_HOST back to '$previous'"
        }
        $exe = Find-Ollama
        if ($exe -ne '' -and (Confirm-Step '   Restart Ollama now so that this takes effect (running chats in Ollama are interrupted)?' $true)) {
            Stop-OllamaApp
            Remove-Item Env:\OLLAMA_HOST -ErrorAction SilentlyContinue
            Start-OllamaApp $exe $previous
            if ((Wait-OllamaApi ([int]$state.port) 60) -eq '') { Write-Warning 'Ollama did not come back after the restart; start it from the Start menu.' }
        }
        else { $restartPending = $true }
    }
    else { Write-Plain 'Not set by this guide (or changed since): left alone' }

    Write-Step 'Firewall rules'
    $names = @($RuleAllow, $RuleBlock, $RuleBlockLocal)
    $present = $false
    foreach ($name in $names) {
        $found = Get-OwnRule $name
        if (-not $found.known -or $null -ne $found.rule) { $present = $true }
    }
    # The block rules go only once Ollama no longer listens on all addresses
    # (a stopped Ollama reads the restored setting when it starts).
    $running = ((Get-OllamaApiVersion ([int]$state.port)) -ne '')
    $listening = @(Get-OllamaListenAddresses ([int]$state.port))
    $stillOpen = (($listening -contains '0.0.0.0' -or $listening -contains '::') -and (ConvertFrom-OllamaHost (Get-EffectiveOllamaHost)).scope -ne 'all')
    if ($present -and $running -and ($restartPending -or $stillOpen)) {
        Stop-Clean (@(
            'Ollama still listens on all addresses until it is restarted, so the firewall rules that keep other networks',
            'out stay for now. Quit Ollama (icon next to the clock > Quit), start it again, then run -Remove once more.'
        ) -join "`n")
    }
    if ($present -or $state.firewallHyperV) {
        [void](Invoke-Elevated (Get-FirewallStepArguments 'remove' '' 0 0 $true $false) 'The firewall rules of this guide are removed.')
        foreach ($name in $names) {
            if ($null -ne (Get-OwnRule $name).rule) { Stop-Setup 'The firewall rules are still there (see the administrator window). Run -Remove again.' }
        }
        Write-Plain 'Firewall rules removed'
        Write-Note 'Rules Windows made itself for ollama.exe (when it asked about networks) stay; they open nothing while Ollama listens on 127.0.0.1 only.'
    }
    else { Write-Plain 'None present' }

    Remove-Item -LiteralPath $StatePath -Force -ErrorAction SilentlyContinue
    Write-Host ''
    Write-Host 'Done. Ollama and the downloaded models were NOT removed. To remove them yourself:' -ForegroundColor Cyan
    Write-Host '  ollama list                      shows the models and their sizes'
    if ($state.alias -ne '') { Write-Host "  ollama rm $($state.alias)" }
    if ($state.model -ne '') { Write-Host "  ollama rm $($state.model)" }
    Write-Host '  Windows Settings > Apps > Installed apps > Ollama > Uninstall     removes Ollama itself'
    Write-Host ''
}

function Invoke-Main {
    if ($Remove -and $DryRun) { Stop-Setup '-Remove and -DryRun cannot be combined.' }
    if ($Remove) {
        Invoke-Remove
        return
    }
    Write-Host 'CYBERTRON local LLM guide' -ForegroundColor Cyan
    $table = Read-ModelTable $ModelTablePath
    $config = Read-GridConfig
    $selection = Select-Model $table
    $chosen = $selection.model
    if ($DryRun) {
        Invoke-DryRun $table $selection $config
        return
    }
    $state = Read-State
    $port = [int](ConvertFrom-OllamaHost (Get-EffectiveOllamaHost)).port
    $context = Get-ModelContext $chosen
    $alias = ConvertTo-AliasName ([string]$chosen.tag)

    $exe = Initialize-Ollama $table $port
    Install-Model $exe $port $chosen $selection.hardware $alias $context
    $state.model = [string]$chosen.tag
    $state.alias = $alias
    $state.context = $context
    $state.port = $port
    Save-State $state
    Test-LocalStep $exe $port $alias

    if ($null -eq $config) {
        Stop-Clean 'The model is installed and tested. Cybertron itself is not installed on this PC yet: run Install-Cybertron.ps1, then this guide again to connect the two.'
    }
    if ($config.mode -eq 'ssh') {
        Write-SshHelp $config $state
        return
    }
    if (-not (Get-Command 'wsl.exe' -ErrorAction SilentlyContinue)) { Stop-Setup 'wsl.exe was not found. Run Install-Cybertron.ps1 first.' }
    # The distribution has to be running (and stay running) from here on.
    $grid = Start-Grid $config
    if ($null -eq $grid) { Write-Note 'Cybertron does not answer yet; continuing with the network part' }
    Enable-Access $config $state $exe
    $outcome = Connect-Provider $config $state $chosen
    Write-Summary $state $outcome
    if ($outcome -eq 'failed') { $script:TestFailed = $true }
}

# Dot-sourcing (". .\Setup-LocalLLM.ps1") only loads the functions (tests).
if ($MyInvocation.InvocationName -eq '.') { return }

$exitCode = 0
$previousEncoding = $null
try {
    try {
        $previousEncoding = [Console]::OutputEncoding
        [Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
    }
    catch { $previousEncoding = $null }
    if ($FirewallStep -ne 'none') { Invoke-FirewallStep }
    else { Invoke-Main }
    if ($script:TestFailed) { $exitCode = 3 }
}
catch {
    Write-Host ''
    if ($script:CleanStop) {
        Write-Host 'LOCAL LLM GUIDE: NOT FINISHED YET' -ForegroundColor Yellow
        Write-Host $_.Exception.Message -ForegroundColor Yellow
        $exitCode = 2
    }
    else {
        Write-Host 'LOCAL LLM GUIDE FAILED' -ForegroundColor Red
        Write-Host $_.Exception.Message -ForegroundColor Red
        $exitCode = 1
    }
    Write-Host ''
    if ($FirewallStep -ne 'none') {
        # This window closes when the script ends: leave time to read.
        try { [void](Read-Host 'Press Enter to close this window') } catch { }
    }
}
finally {
    if ($null -ne $previousEncoding) {
        try { [Console]::OutputEncoding = $previousEncoding } catch { }
    }
}
exit $exitCode
