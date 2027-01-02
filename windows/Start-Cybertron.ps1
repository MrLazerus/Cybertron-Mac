<#
.SYNOPSIS
    Starts Cybertron and opens its UI as a desktop app window.

.DESCRIPTION
    Reads %LOCALAPPDATA%\Cybertron\config.json (written by Install-Cybertron.ps1).
    WSL mode: boots the distribution, keeps it alive with a hidden
    "wsl --exec sleep infinity" process (WSL stops idle distributions otherwise),
    waits for the control server and opens the UI in an Edge/Chrome app window.
    SSH/VM mode: waits for the VM's control server and opens the UI.
    Cybertron has no login by default: the window opens straight into the grid
    and nothing has to be typed, on the first run or later. (Only a server
    switched to CYBERTRON_AUTH=password asks for a password; for that case the
    launcher still shows the setup token on first run.)
    Local LLM (only after windows\Setup-LocalLLM.ps1 was run): at every start the
    launcher points the name windows-host.cybertron.internal inside the
    distribution at the address this PC currently has there, so the provider
    keeps working when that address changes with a Windows restart.

    Works with Windows PowerShell 5.1 and is safe to run from a hidden window:
    problems are reported in message boxes.

.PARAMETER NoBrowser
    Start the VM side only (used by the optional sign-in autostart shortcut).
.PARAMETER Stop
    Stop the keep-alive process and shut the WSL distribution down.
.PARAMETER ShowToken
    Does nothing on a default installation except explain that there is no
    login. Only with CYBERTRON_AUTH=password on the server: show the setup token
    again.
#>
[CmdletBinding()]
param(
    [switch]$NoBrowser,
    [switch]$Stop,
    [switch]$ShowToken,
    [ValidateRange(5, 900)]
    [int]$TimeoutSeconds = 150
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
# wsl.exe prints UTF-16 unless this is set (old versions ignore it:
# Invoke-Captured copes with both).
$env:WSL_UTF8 = '1'

$AppDir = Join-Path $env:LOCALAPPDATA 'Cybertron'
$ConfigPath = Join-Path $AppDir 'config.json'
$KeepAlivePidFile = Join-Path $AppDir 'keepalive.pid'
# Written by Setup-LocalLLM.ps1 (absent unless the local LLM guide was run).
$LocalLlmStatePath = Join-Path $AppDir 'local-llm.json'

function Show-Message([string]$Text, [string]$Kind) {
    Write-Host $Text
    try {
        Add-Type -AssemblyName System.Windows.Forms
        $icon = [System.Windows.Forms.MessageBoxIcon]::Information
        if ($Kind -eq 'error') { $icon = [System.Windows.Forms.MessageBoxIcon]::Error }
        [void][System.Windows.Forms.MessageBox]::Show($Text, 'Cybertron', [System.Windows.Forms.MessageBoxButtons]::OK, $icon)
    }
    catch {
        # No desktop session (for example a remote shell): the console text above is enough.
    }
}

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
        $lines += ([string]$item).Replace([string][char]0, '').TrimEnd()
    }
    return New-Object PSObject -Property @{ Code = $code; Lines = $lines; Text = ($lines -join "`n") }
}

function Get-Setting($Object, [string]$Name, $Default) {
    if ($null -ne $Object) {
        $property = $Object.PSObject.Properties[$Name]
        if ($null -ne $property -and $null -ne $property.Value -and ([string]$property.Value) -ne '') {
            return $property.Value
        }
    }
    return $Default
}

function Read-GridConfig {
    $raw = $null
    if (Test-Path $ConfigPath) {
        try {
            $raw = (Get-Content -Path $ConfigPath -Raw) | ConvertFrom-Json
        }
        catch {
            throw "The settings file $ConfigPath is damaged. Run Install-Cybertron.ps1 again."
        }
    }
    $config = @{
        mode    = [string](Get-Setting $raw 'mode' 'wsl')
        distro  = [string](Get-Setting $raw 'distro' 'Cybertron')
        sshHost = [string](Get-Setting $raw 'sshHost' '')
        address = [string](Get-Setting $raw 'address' 'localhost')
        port    = [int](Get-Setting $raw 'port' 7717)
    }
    if ($config.mode -ne 'wsl' -and $config.mode -ne 'ssh') { throw "Unknown mode '$($config.mode)' in $ConfigPath." }
    if ($config.distro -notmatch '^[A-Za-z0-9._-]+$') { throw "Invalid distribution name in $ConfigPath." }
    if ($config.address -notmatch '^[A-Za-z0-9._:-]+$') { throw "Invalid address in $ConfigPath." }
    if ($config.port -lt 1 -or $config.port -gt 65535) { throw "Invalid port in $ConfigPath." }
    return $config
}

# GET <base>/api/auth -> parsed JSON, or $null when the server is not there yet.
function Get-GridAuth([string]$BaseUrl) {
    $response = $null
    try {
        $request = [System.Net.WebRequest]::Create($BaseUrl + '/api/auth')
        $request.Method = 'GET'
        $request.Timeout = 3000
        $request.ReadWriteTimeout = 3000
        $request.Proxy = $null
        $response = $request.GetResponse()
        $reader = New-Object System.IO.StreamReader($response.GetResponseStream())
        $text = $reader.ReadToEnd()
        $reader.Close()
        return ($text | ConvertFrom-Json)
    }
    catch {
        return $null
    }
    finally {
        if ($null -ne $response) { $response.Close() }
    }
}

# keepalive.pid: line 1 = process id, line 2 = the distribution it keeps alive
# (files written by older versions only have line 1).
function Read-KeepAliveRecord {
    $record = @{ id = 0; distro = '' }
    if (-not (Test-Path -LiteralPath $KeepAlivePidFile)) { return $record }
    $lines = @(Get-Content -LiteralPath $KeepAlivePidFile -ErrorAction SilentlyContinue)
    if ($lines.Count -ge 1) {
        $id = 0
        if ([int]::TryParse(([string]$lines[0]).Trim(), [ref]$id)) { $record.id = $id }
    }
    if ($lines.Count -ge 2) { $record.distro = ([string]$lines[1]).Trim() }
    return $record
}

# $true unless the command line is known and is not our keep-alive (the
# process id may have been reused by an unrelated wsl.exe).
function Test-KeepAliveCommandLine([string]$CommandLine) {
    if ($CommandLine -eq '') { return $true }
    return ($CommandLine -match 'sleep\s+infinity')
}

function Get-KeepAliveProcess {
    $record = Read-KeepAliveRecord
    if ($record.id -le 0) { return $null }
    $process = Get-Process -Id $record.id -ErrorAction SilentlyContinue
    if ($null -eq $process -or $process.ProcessName -ne 'wsl') { return $null }
    $commandLine = ''
    try {
        $info = Get-CimInstance -ClassName Win32_Process -Filter ('ProcessId=' + $record.id) -ErrorAction Stop
        if ($null -ne $info -and $null -ne $info.CommandLine) { $commandLine = [string]$info.CommandLine }
    }
    catch { }
    if (-not (Test-KeepAliveCommandLine $commandLine)) { return $null }
    return $process
}

# Does a running keep-alive have to be replaced? Yes when it belongs to another
# distribution, or when an old one-line pid file does not say which one.
function Test-KeepAliveStale([string]$RecordedDistro, [string]$Distro) {
    return ($RecordedDistro -eq '' -or $RecordedDistro -ine $Distro)
}

# WSL shuts a distribution down shortly after its last session ends, even with
# systemd services running. One hidden, idle session keeps the programs alive.
# It is started from Windows, so it does not depend on interop inside WSL.
function Start-KeepAlive([string]$Distro) {
    if ($null -ne (Get-KeepAliveProcess)) {
        if (-not (Test-KeepAliveStale (Read-KeepAliveRecord).distro $Distro)) { return }
        # Only the old keep-alive process is stopped; the other distribution
        # itself (and whatever runs in it) is left to WSL's normal idle handling.
        Stop-KeepAlive
    }
    if (-not (Test-Path -LiteralPath $AppDir)) { [void](New-Item -ItemType Directory -Path $AppDir -Force) }
    $process = Start-Process -FilePath 'wsl.exe' -ArgumentList ('-d ' + $Distro + ' --exec sleep infinity') -WindowStyle Hidden -PassThru
    Set-Content -LiteralPath $KeepAlivePidFile -Value @([string]$process.Id, $Distro) -Encoding ASCII
}

function Stop-KeepAlive {
    $process = Get-KeepAliveProcess
    if ($null -ne $process) {
        Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
    }
    Remove-Item -LiteralPath $KeepAlivePidFile -Force -ErrorAction SilentlyContinue
}

function Get-WslAddress([string]$Distro) {
    $result = Invoke-Captured 'wsl.exe' @('-d', $Distro, '--exec', 'hostname', '-I')
    if ($result.Code -ne 0) { return '' }
    foreach ($part in ($result.Text -split '\s+')) {
        if ($part -match '^\d{1,3}(\.\d{1,3}){3}$') { return $part }
    }
    return ''
}

# 'none' (no login: the default) or 'password', from the /api/auth answer.
# Servers older than the CYBERTRON_AUTH setting do not say: they have a login.
function Get-AuthMode($Auth) {
    $mode = [string](Get-Setting $Auth 'auth' 'password')
    if ($mode -eq 'none') { return 'none' }
    return 'password'
}

# Password mode only (never called for a server without a login).
function Get-SetupToken($Config) {
    if ($Config.mode -ne 'wsl') { return '' }
    $result = Invoke-Captured 'wsl.exe' @('-d', $Config.distro, '-u', 'root', '--exec', 'cat', '/etc/cybertron/setup-token')
    if ($result.Code -eq 0 -and $result.Lines.Count -gt 0) { return $result.Lines[0].Trim() }
    return ''
}

function Show-SetupToken($Config) {
    $token = Get-SetupToken $Config
    if ($token -ne '') {
        $copied = ''
        try {
            Set-Clipboard -Value $token
            $copied = "`n`nIt has been copied to the clipboard."
        }
        catch { }
        Show-Message ("Cybertron first-run setup`n`nSetup token:  $token`n`nPaste it on the setup page to choose your admin password.$copied") 'info'
    }
    else {
        $where = 'sudo cat /etc/cybertron/setup-token'
        if ($Config.sshHost -ne '') { $where = "ssh $($Config.sshHost) sudo cat /etc/cybertron/setup-token" }
        Show-Message ("Cybertron first-run setup`n`nThe setup page asks for a setup token. Read it from the VM with:`n`n  $where") 'info'
    }
}

function Find-AppBrowser {
    $candidates = @()
    $roots = @(${env:ProgramFiles(x86)}, $env:ProgramFiles, $env:LOCALAPPDATA)
    foreach ($root in $roots) {
        if ($root) { $candidates += (Join-Path $root 'Microsoft\Edge\Application\msedge.exe') }
    }
    foreach ($root in $roots) {
        if ($root) { $candidates += (Join-Path $root 'Google\Chrome\Application\chrome.exe') }
    }
    foreach ($name in @('msedge.exe', 'chrome.exe')) {
        foreach ($hive in @('HKCU:', 'HKLM:')) {
            $key = $hive + '\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\' + $name
            try {
                $value = (Get-Item -Path $key -ErrorAction Stop).GetValue('')
                if ($value) { $candidates += ([string]$value).Trim('"') }
            }
            catch { }
        }
    }
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path $candidate)) { return $candidate }
    }
    return ''
}

function Open-GridWindow([string]$Url) {
    $browser = Find-AppBrowser
    if ($browser -ne '') {
        # --app gives a chromeless window, like an installed desktop application.
        Start-Process -FilePath $browser -ArgumentList ('--app=' + $Url + ' --window-size=1600,1000')
    }
    else {
        Start-Process $Url
    }
}

function Wait-ForGrid($Config) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    $addresses = @($Config.address)
    if ($Config.mode -eq 'wsl' -and $Config.address -eq 'localhost') { $addresses += '127.0.0.1' }
    $triedWslAddress = $false
    $started = Get-Date
    while ((Get-Date) -lt $deadline) {
        foreach ($address in $addresses) {
            $base = 'http://' + $address + ':' + $Config.port
            $auth = Get-GridAuth $base
            if ($null -ne $auth) {
                return @{ base = $base; auth = $auth }
            }
        }
        # localhost forwarding can be off (custom .wslconfig, VPNs): try the VM address too.
        # (It only answers there when the server was bound to more than loopback on purpose;
        # the default in WSL is 127.0.0.1.)
        if ($Config.mode -eq 'wsl' -and -not $triedWslAddress -and ((Get-Date) - $started).TotalSeconds -gt 8) {
            $triedWslAddress = $true
            $wslAddress = Get-WslAddress $Config.distro
            if ($wslAddress -ne '') { $addresses += $wslAddress }
        }
        Start-Sleep -Milliseconds 700
    }
    return $null
}

function Get-FailureHelp($Config) {
    $url = 'http://' + $Config.address + ':' + $Config.port + '/'
    if ($Config.mode -eq 'wsl') {
        $state = Invoke-Captured 'wsl.exe' @('-d', $Config.distro, '-u', 'root', '--exec', 'systemctl', 'is-active', 'cybertron.service')
        $detail = $state.Text.Trim()
        if ($detail -eq '') { $detail = 'unknown' }
        return (@(
            "Cybertron did not answer at $url within $TimeoutSeconds seconds.",
            '',
            "Service state inside $($Config.distro): $detail",
            '',
            'To look at the log, open PowerShell and run:',
            "  wsl -d $($Config.distro) -u root journalctl -u cybertron -n 50",
            '',
            'Cybertron listens on 127.0.0.1 inside WSL and Windows reaches it through WSL',
            'localhost forwarding. If you switched that off (localhostForwarding=false in',
            '%UserProfile%\.wslconfig), switch it back on and run "wsl --shutdown".',
            '',
            'Re-running Install-Cybertron.ps1 repairs a broken installation.'
        ) -join "`n")
    }
    return (@(
        "Cybertron did not answer at $url within $TimeoutSeconds seconds.",
        '',
        'Make sure the virtual machine is running and reachable from Windows',
        '(its address may have changed: re-run Install-Cybertron.ps1 -Mode ssh -SshHost user@new-address).',
        '',
        'Cybertron has no login; instead the VM only accepts connections from the addresses',
        'in CYBERTRON_ALLOW_FROM (this PC, as it was when Cybertron was installed). If the',
        'address of THIS PC changed, let it in again:',
        '  Install-Cybertron.ps1 -AllowFrom auto',
        'or, in the VM:',
        '  sudo bash /opt/cybertron/vm/provision.sh --skip-packages --allow-from <address of this PC>',
        '',
        'In the VM, check:  sudo systemctl status cybertron   and   sudo /opt/cybertron/vm/gridctl access'
    ) -join "`n")
}

# ---------------------------------------------------------------------------
# Local LLM on this PC (Setup-LocalLLM.ps1)
# ---------------------------------------------------------------------------

# "default via 172.30.96.1 dev eth0 ..." -> 172.30.96.1
function Get-DefaultGatewayFromRoute([string[]]$Lines) {
    foreach ($line in @($Lines)) {
        if ([string]$line -match '^\s*default\s+via\s+(\d{1,3}(\.\d{1,3}){3})\b') { return $Matches[1] }
    }
    return ''
}

# What Setup-LocalLLM.ps1 remembered, or $null when it was never run (or its
# file does not hold a name that is safe to write into /etc/hosts).
function Read-LocalLlmState {
    if (-not (Test-Path -LiteralPath $LocalLlmStatePath)) { return $null }
    try { $raw = (Get-Content -LiteralPath $LocalLlmStatePath -Raw) | ConvertFrom-Json }
    catch { return $null }
    $state = @{
        hostName = [string](Get-Setting $raw 'hostName' '')
        network  = [string](Get-Setting $raw 'network' '')
        gateway  = [string](Get-Setting $raw 'gateway' '')
        script   = [string](Get-Setting $raw 'scriptPath' 'Setup-LocalLLM.ps1')
    }
    if ($state.hostName -notmatch '^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*\.internal$') { return $null }
    if ($state.network -ne 'nat' -and $state.network -ne 'mirrored') { return $null }
    return $state
}

# 'nat', 'mirrored', another word WSL reports, or '' when it does not say.
function Get-WslNetworkingMode([string]$Distro) {
    $result = Invoke-Captured 'wsl.exe' @('-d', $Distro, '-u', 'root', '--exec', 'wslinfo', '--networking-mode')
    if ($result.Code -eq 0) {
        foreach ($line in @($result.Lines)) {
            $word = ([string]$line).Trim().ToLower()
            if ($word -match '^[a-z]+$') { return $word }
        }
    }
    return ''
}

# Is the local LLM set-up still right for the network WSL has now? Returns ''
# or what to tell the user. The firewall rule only lets in the WSL network it
# was made for, so a changed network needs Setup-LocalLLM.ps1 once more.
function Get-LocalLlmAdvice($State, [string]$Network, [string]$Address) {
    $fix = "Run this once more (it only repairs what changed):`n`n  powershell -ExecutionPolicy Bypass -File `"$($State.script)`""
    if ($Network -ne $State.network) {
        return "Local LLM: WSL now uses the networking mode '$Network' (it was '$($State.network)' when the local LLM was set up), so the programs may not reach Ollama on this PC.`n`n$fix"
    }
    if ($Network -eq 'nat' -and $State.gateway -ne '' -and $Address -ne $State.gateway) {
        return "Local LLM: Windows gave the WSL network a new address ($Address instead of $($State.gateway)). The firewall rule that lets Cybertron reach Ollama on this PC was made for the old one, so the local model does not answer until the rule is renewed.`n`n$fix"
    }
    return ''
}

# Points the fixed host name of this PC (windows-host.cybertron.internal) at
# the address the PC has inside the distribution right now: 127.0.0.1 with
# mirrored WSL networking, the default gateway with NAT (it can change when
# Windows restarts, and WSL writes /etc/hosts anew at every start). Returns
# advice for the user, or ''.
function Update-LocalLlmHost($Config) {
    if ($Config.mode -ne 'wsl') { return '' }
    $state = Read-LocalLlmState
    if ($null -eq $state) { return '' }
    $network = Get-WslNetworkingMode $Config.distro
    if ($network -eq '') { $network = $state.network }
    $address = ''
    if ($network -eq 'mirrored') { $address = '127.0.0.1' }
    elseif ($network -eq 'nat') {
        $route = Invoke-Captured 'wsl.exe' @('-d', $Config.distro, '-u', 'root', '--exec', 'ip', '-4', 'route', 'show', 'default')
        if ($route.Code -eq 0) { $address = Get-DefaultGatewayFromRoute $route.Lines }
    }
    if ($address -notmatch '^\d{1,3}(\.\d{1,3}){3}$') { return (Get-LocalLlmAdvice $state $network $state.gateway) }
    $escaped = $state.hostName.Replace('.', '\.')
    # Two sed calls: drop the old line, then append the new one to the last line.
    [void](Invoke-Captured 'wsl.exe' @('-d', $Config.distro, '-u', 'root', '--exec', 'sed', '-i', ('/[[:space:]]' + $escaped + '$/d'), '/etc/hosts'))
    [void](Invoke-Captured 'wsl.exe' @('-d', $Config.distro, '-u', 'root', '--exec', 'sed', '-i', ('$s/$/\n' + $address + '\t' + $state.hostName + '/'), '/etc/hosts'))
    return (Get-LocalLlmAdvice $state $network $address)
}

# ---------------------------------------------------------------------------
# Use GPU (Cybertron-Gpu.ps1)
# ---------------------------------------------------------------------------

# The arguments for powershell.exe, '' when this installation has no GPU part or
# the grid is in a virtual machine of its own (its GPU is not this PC's).
function Get-GpuArguments($Config, [string]$Words) {
    $script = Join-Path $AppDir 'Cybertron-Gpu.ps1'
    if ($Config.mode -ne 'wsl' -or -not (Test-Path -LiteralPath $script)) { return '' }
    return ('-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $script + '" ' + $Words)
}

# The helper behind the switch in Settings. Started each time: a second one sees
# the first and ends at once, so exactly one runs.
function Start-GpuHelper($Config) {
    $arguments = Get-GpuArguments $Config '-Mode helper'
    if ($arguments -eq '') { return }
    Start-Process -FilePath (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe') -ArgumentList $arguments -WindowStyle Hidden
}

# Before the distribution is stopped: Use GPU off, its helper and jobs ended.
function Stop-GpuPart($Config) {
    $arguments = Get-GpuArguments $Config '-Mode end'
    if ($arguments -eq '') { return }
    Start-Process -FilePath (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe') -ArgumentList $arguments -WindowStyle Hidden -Wait
}

# Dot-sourcing (". .\Start-Cybertron.ps1") only loads the functions (tests).
if ($MyInvocation.InvocationName -eq '.') { return }

# Linux commands answer in UTF-8; there may be no console (hidden window).
try { [Console]::OutputEncoding = New-Object Text.UTF8Encoding($false) } catch { }

try {
    $config = Read-GridConfig

    if ($Stop) {
        try { Stop-GpuPart $config } catch { Write-Host ('Use GPU could not be ended: ' + $_.Exception.Message) }
        Stop-KeepAlive
        if ($config.mode -eq 'wsl') {
            [void](Invoke-Captured 'wsl.exe' @('--terminate', $config.distro))
            Write-Host "Cybertron stopped ($($config.distro) terminated)."
        }
        else {
            Write-Host 'Nothing to stop on Windows in VM mode; shut the virtual machine down from its hypervisor.'
        }
        exit 0
    }

    if ($config.mode -eq 'wsl') {
        if (-not (Get-Command 'wsl.exe' -ErrorAction SilentlyContinue)) {
            throw 'wsl.exe was not found. Run Install-Cybertron.ps1 first.'
        }
        Start-KeepAlive $config.distro
    }

    $ready = Wait-ForGrid $config
    if ($null -eq $ready) {
        Show-Message (Get-FailureHelp $config) 'error'
        exit 1
    }

    $url = $ready.base + '/'
    # Never a reason not to start either: without it only the switch in Settings does not work.
    try { Start-GpuHelper $config } catch { Write-Host ('The helper of Use GPU did not start: ' + $_.Exception.Message) }
    $authMode = Get-AuthMode $ready.auth
    $setupRequired = [bool](Get-Setting $ready.auth 'setup_required' $false)
    # Never a reason not to start: a problem here only affects the local model.
    $llmAdvice = ''
    try { $llmAdvice = [string](Update-LocalLlmHost $config) } catch { $llmAdvice = '' }
    if ($NoBrowser) {
        Write-Host "Cybertron is running at $url"
        if ($llmAdvice -ne '') { Write-Host $llmAdvice }
        exit 0
    }
    Open-GridWindow $url
    if ($llmAdvice -ne '') { Show-Message $llmAdvice 'info' }
    if ($authMode -eq 'none') {
        # No login: no token is read, shown or needed.
        if ($ShowToken) {
            Show-Message ("Cybertron has no login: there is no setup token and no password.`n`nThe window opens straight into the grid. (A password can be switched on in the VM with:  sudo bash /opt/cybertron/vm/provision.sh --skip-packages --auth password)") 'info'
        }
    }
    elseif ($setupRequired -or $ShowToken) {
        Show-SetupToken $config
    }
    exit 0
}
catch {
    Show-Message ("Cybertron could not start.`n`n" + $_.Exception.Message) 'error'
    exit 1
}
