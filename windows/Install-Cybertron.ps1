<#
.SYNOPSIS
    Installs, updates or removes Cybertron: the Linux side in WSL2 (default) or in
    any Ubuntu 24.04 VM reachable over SSH, and the Windows launcher + shortcuts.

.DESCRIPTION
    -Mode wsl (default)
        Creates a DEDICATED WSL2 distribution (Ubuntu 24.04, named "Cybertron"),
        streams this repository into it, runs vm/provision.sh and creates
        Start Menu + Desktop shortcuts that open the UI. The distribution is
        locked down by provision.sh: Windows drives are not mounted and Windows
        apps cannot be started from inside it (see -KeepWindowsDrives).
        The installer never needs /mnt/c.
    -Mode ssh -SshHost user@address
        For an Ubuntu 24.04 VM in Hyper-V, VMware, VirtualBox or Parallels: copies the
        repository with scp, runs "sudo vm/provision.sh" over ssh and remembers
        the VM address for the launcher.

    Cybertron has no login: the UI opens straight into the grid. In WSL mode it
    only listens on 127.0.0.1 inside the distribution (this PC reaches it through
    WSL localhost forwarding). In ssh mode the VM only accepts connections from
    this PC: the address the installer's ssh connection comes from is written to
    CYBERTRON_ALLOW_FROM on the first installation (see -AllowFrom).

    Re-running the installer WITHOUT options updates the existing installation:
    mode, distribution, VM address, ports and options are read back from
    %LOCALAPPDATA%\Cybertron\config.json. Options given on the command line win.

    An installation this build does not recognise is not updated:
    vm/provision.sh stops before it changes anything and says so. The same when
    this folder is older than the installed version (see -AllowDowngrade).
    Do not change the grid by hand while an update runs.

    Works with Windows PowerShell 5.1. Administrator rights are only needed if
    the WSL Windows feature itself still has to be installed.

.PARAMETER Distro
    WSL distribution to install into (default: Cybertron, created if missing).
    An existing distribution that Cybertron did not create is only used with -Force.
.PARAMETER Port
    Control server port. Only changed on the server when given explicitly
    (default 7717 on a new installation).
.PARAMETER Force
    Allow provisioning an existing WSL distribution that was not created by
    this installer. With -Uninstall: remove the Windows side even if the Linux
    side could not be removed.
.PARAMETER KeepWindowsDrives
    WSL only. Keep the Windows drives (/mnt/c) and Windows interop available in
    the distribution. Every program can then read and WRITE your Windows files and
    run Windows apps as you. Not recommended.
.PARAMETER AllowFrom
    ssh mode only. Who may open the UI besides the VM itself: a comma separated
    list of IP addresses / CIDRs (for example 192.168.1.20,192.168.1.0/24), or
    "auto" for the address this PC connects from. Replaces the list stored in
    the VM. Without it the stored list is kept; on the first installation it is
    this PC's address. Use "-AllowFrom auto" after this PC's address changed.
.PARAMETER AllowDowngrade
    Install this folder although its version is older than the installed one.
    The older version may not understand the database and settings of the newer
    one. Only for this run: it is never saved.
.PARAMETER Autostart
    Start the VM side when you sign in (a Startup shortcut). Kept on re-runs.
.PARAMETER NoAutostart
    Remove the sign-in autostart.
.PARAMETER LocalLLM
    After a successful installation or update, start the local LLM guide
    (windows\Setup-LocalLLM.ps1: hardware check, Ollama, a model, the provider in
    Cybertron). The guide asks before it changes anything. Without this switch
    the installer never starts it.
.PARAMETER Uninstall
    Remove Cybertron: stops the keep-alive, runs the Linux-side uninstaller and
    removes the launcher, settings and shortcuts.
.PARAMETER RemoveDistro
    With -Uninstall: also delete the WSL distribution, with everything in it.
    Only done for a distribution this installer created. The one "Use GPU" made
    for itself (Cybertron-GPU, with its models and results) goes too.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\windows\Install-Cybertron.ps1

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\windows\Install-Cybertron.ps1 -Mode ssh -SshHost grid@192.168.64.12

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\windows\Install-Cybertron.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [ValidateSet('wsl', 'ssh')]
    [string]$Mode = 'wsl',
    [string]$SshHost = '',
    [string]$Distro = 'Cybertron',
    [ValidateRange(1, 65535)]
    [int]$Port = 7717,
    [ValidateRange(1, 65535)]
    [int]$SshPort = 22,
    [switch]$WithNode,
    [string]$AllowFrom = '',
    [switch]$AllowDowngrade,
    [switch]$Autostart,
    [switch]$NoAutostart,
    [switch]$NoShortcuts,
    [switch]$NoLaunch,
    [switch]$Force,
    [switch]$KeepWindowsDrives,
    [switch]$LocalLLM,
    [switch]$Uninstall,
    [switch]$RemoveDistro
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
# wsl.exe prints UTF-16 unless this is set (and old versions ignore it:
# Invoke-Captured copes with both).
$env:WSL_UTF8 = '1'

# Functions never see the script's own $PSBoundParameters: keep a copy.
$BoundParameters = @{}
foreach ($boundKey in $PSBoundParameters.Keys) { $BoundParameters[$boundKey] = $PSBoundParameters[$boundKey] }

$RepoRoot = Split-Path -Parent $PSScriptRoot
$AppDir = Join-Path $env:LOCALAPPDATA 'Cybertron'
$ConfigPath = Join-Path $AppDir 'config.json'
$KeepAlivePidFile = Join-Path $AppDir 'keepalive.pid'

$DefaultDistro = 'Cybertron'
$BaseDistro = 'Ubuntu-24.04'
$DefaultPort = 7717
$NamePattern = '^[A-Za-z0-9._-]+$'
$SshHostPattern = '^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+$'
# "wsl --install --name" exists since WSL 2.4.4.
$MinWslForName = New-Object System.Version(2, 4, 4)
# Inside the VM. /opt is writable by root only, so no program account can
# pre-create or swap these paths (unlike /tmp and /var/tmp).
$LinuxWork = '/opt/cybertron-src'
$LinuxBootstrap = '/opt/cybertron-bootstrap.sh'
# Written into a distribution this installer created (never present in a
# personal distribution).
$DedicatedMarker = '/etc/.cybertron-dedicated'
$KeepDrivesOption = '--wsl-keep-windows-drives'
# -AllowFrom: IPs / CIDRs only (it becomes part of a remote command line), or "auto".
$AllowFromPattern = '^[0-9A-Fa-f:./,]+$'
# Secret and data files (.env, databases, logs) never leave this PC: programs could read them in the VM.
$TarExcludes = @('.git', '.venv', 'node_modules', '__pycache__', '.pytest_cache', '*.pyc', '.env', '.env.*', '*.db', '*.db-wal', '*.db-shm', '*.log')

function Write-Step([string]$Text) {
    Write-Host ''
    Write-Host ('>> ' + $Text) -ForegroundColor Cyan
}

function Write-Note([string]$Text) {
    Write-Host ('   ' + $Text) -ForegroundColor DarkGray
}

function Stop-Install([string]$Text) {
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
        $text = ([string]$item).Replace([string][char]0, '').TrimEnd()
        $lines += $text
    }
    return New-Object PSObject -Property @{ Code = $code; Lines = $lines; Text = ($lines -join "`n") }
}

# Quotes one argument for a Windows command line (our arguments never contain
# double quotes, so wrapping is enough).
function Format-Argument([string]$Value) {
    if ($Value -eq '') { return '""' }
    if ($Value -match '[\s;&|<>^$]') {
        # A trailing backslash would escape the closing quote.
        if ($Value.EndsWith('\')) { $Value = $Value + '\' }
        return '"' + $Value + '"'
    }
    return $Value
}

# Runs a native executable attached to this console (live output, password
# prompts work) and returns its exit code. Start-Process is used instead of the
# call operator so the executable's output never ends up in a function result.
function Invoke-Streamed([string]$Exe, [string[]]$Arguments) {
    $quoted = @()
    foreach ($argument in $Arguments) { $quoted += (Format-Argument $argument) }
    $process = Start-Process -FilePath $Exe -ArgumentList ($quoted -join ' ') -NoNewWindow -PassThru
    # Touching Handle makes ExitCode available after the process ends (5.1 quirk).
    $null = $process.Handle
    $process.WaitForExit()
    return $process.ExitCode
}

# Runs one cmd.exe command line (used for "<" and ">" redirection of binary
# data: a PowerShell 5.1 pipeline would re-encode the bytes). File names are
# passed through environment variables (%NAME%) so that no path, whatever
# characters it contains, is ever quoted or re-encoded on the way.
function Invoke-CmdLine([string]$CommandLine, [string]$WorkingDirectory) {
    $cmd = Join-Path $env:SystemRoot 'System32\cmd.exe'
    $process = Start-Process -FilePath $cmd -ArgumentList ('/d /s /c "' + $CommandLine + '"') `
        -WorkingDirectory $WorkingDirectory -NoNewWindow -PassThru
    $null = $process.Handle
    $process.WaitForExit()
    return $process.ExitCode
}

function Write-UnixFile([string]$Path, [string]$Text) {
    $unix = $Text.Replace("`r`n", "`n")
    [IO.File]::WriteAllText($Path, $unix, (New-Object Text.UTF8Encoding($false)))
}

# The Linux-side bootstrap. Generated here (with LF line endings) so it works
# even when the repository was checked out with CRLF line endings.
$BootstrapScript = @'
#!/bin/bash
# Generated by Install-Cybertron.ps1. Runs as root.
#   bootstrap.sh staged <dir>  [provision options]   source tree already unpacked in <dir>
#   bootstrap.sh tgz    <file> [provision options]   unpack <file> first
# The source tree is removed afterwards; the exit code is the one of vm/provision.sh.
set -eu
set -o pipefail
mode="${1:-}"
src="${2:-}"
[ -n "$mode" ] && [ -n "$src" ] || { echo "bootstrap: usage: staged <dir> | tgz <file>" >&2; exit 1; }
shift 2
work=""
cleanup() { [ -z "$work" ] || rm -rf "$work"; }
trap cleanup EXIT
case "$mode" in
    staged)
        work="$src"
        ;;
    tgz)
        # /opt is writable by root only: no other account can pre-create or swap this directory.
        work=/opt/cybertron-src
        rm -rf "$work"
        mkdir -m 700 "$work"
        tar -C "$work" --no-same-owner --no-same-permissions -xzf "$src"
        rm -f "$src"
        ;;
    *)
        echo "bootstrap: unknown mode: $mode" >&2
        exit 1
        ;;
esac
if [ ! -f "$work/vm/provision.sh" ]; then
    echo "bootstrap: the Cybertron source did not arrive completely ($work/vm/provision.sh is missing)" >&2
    exit 1
fi
# A Windows checkout may have CRLF line endings: normalise every text file
# (grep -I skips binary files such as images).
find "$work" -type f -exec grep -Iq $'\r$' {} \; -exec sed -i 's/\r$//' {} +
chmod 755 "$work/vm/provision.sh" "$work/vm/gridctl"
rc=0
bash "$work/vm/provision.sh" "$@" || rc=$?
exit "$rc"
'@

# ---------------------------------------------------------------------------
# Settings: saved config.json + command line -> effective settings (pure)
# ---------------------------------------------------------------------------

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

function ConvertTo-Bool($Value) {
    if ($Value -is [bool]) { return $Value }
    return (@('true', '1', 'yes') -contains ([string]$Value).ToLower())
}

function ConvertTo-PortNumber($Value, [int]$Default) {
    $number = 0
    if ([int]::TryParse(([string]$Value).Trim(), [ref]$number) -and $number -ge 1 -and $number -le 65535) { return $number }
    return $Default
}

# Validates a parsed config.json. Returns a hashtable, or $null when the
# content cannot be trusted (then the installer behaves like a first install).
function ConvertTo-SavedSettings($Raw) {
    if ($null -eq $Raw) { return $null }
    $mode = [string](Get-Field $Raw 'mode' '')
    if ($mode -ne 'wsl' -and $mode -ne 'ssh') { return $null }
    $saved = @{
        mode              = $mode
        distro            = [string](Get-Field $Raw 'distro' '')
        sshHost           = [string](Get-Field $Raw 'sshHost' '')
        sshPort           = (ConvertTo-PortNumber (Get-Field $Raw 'sshPort' 22) 22)
        address           = [string](Get-Field $Raw 'address' '')
        port              = (ConvertTo-PortNumber (Get-Field $Raw 'port' 0) 0)
        withNode          = (ConvertTo-Bool (Get-Field $Raw 'withNode' $false))
        keepWindowsDrives = (ConvertTo-Bool (Get-Field $Raw 'keepWindowsDrives' $false))
        createdDistro     = (ConvertTo-Bool (Get-Field $Raw 'createdDistro' $false))
    }
    if ($saved.distro -ne '' -and $saved.distro -notmatch $NamePattern) { $saved.distro = '' }
    if ($saved.sshHost -ne '' -and $saved.sshHost -notmatch $SshHostPattern) { $saved.sshHost = '' }
    if ($mode -eq 'wsl' -and $saved.distro -eq '') { return $null }
    return $saved
}

function Read-SavedSettings([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return $null }
    try {
        $raw = (Get-Content -LiteralPath $Path -Raw) | ConvertFrom-Json
    }
    catch {
        Write-Warning "Ignoring the damaged settings file $Path"
        return $null
    }
    $saved = ConvertTo-SavedSettings $raw
    if ($null -eq $saved) { Write-Warning "Ignoring the settings file $Path (unknown content)" }
    return $saved
}

# What to say when saved Cybertron settings name another target than this run.
function Get-RetargetWarning($Saved) {
    $old = "the VM $($Saved.sshHost)"
    if ($Saved.mode -eq 'wsl') { $old = "the WSL distribution '$($Saved.distro)'" }
    return "An existing Cybertron installation in $old is recorded in $ConfigPath. It is NOT touched, but after this run the Cybertron shortcut opens the new target instead. Programs and settings do not move with it."
}

# Merges what the user typed ($Bound: a copy of $PSBoundParameters) with what
# the previous run saved. Explicit options always win; saved values are only
# inherited for the SAME target (same mode and same distribution / VM).
function Resolve-InstallSettings($Bound, $Saved) {
    $inherited = @()
    $warnings = @()

    $modeBound = $Bound.ContainsKey('Mode')
    if ($modeBound) { $mode = [string]$Bound['Mode'] }
    elseif ($Bound.ContainsKey('SshHost') -and -not $Bound.ContainsKey('Distro')) { $mode = 'ssh' }
    elseif ($Bound.ContainsKey('Distro') -and -not $Bound.ContainsKey('SshHost')) { $mode = 'wsl' }
    elseif ($null -ne $Saved) { $mode = $Saved.mode; $inherited += "mode $mode" }
    else { $mode = 'wsl' }
    if ($mode -ne 'wsl' -and $mode -ne 'ssh') { throw "Unknown mode '$mode'." }

    $savedSameMode = ($null -ne $Saved -and $Saved.mode -eq $mode)
    $distro = ''
    $sshHost = ''
    $sameTarget = $false
    if ($mode -eq 'wsl') {
        if ($Bound.ContainsKey('Distro')) { $distro = [string]$Bound['Distro'] }
        elseif ($savedSameMode) { $distro = $Saved.distro; $inherited += "distribution $distro" }
        else { $distro = $DefaultDistro }
        if ($distro -notmatch $NamePattern) { throw "Invalid distribution name: '$distro'" }
        $sameTarget = ($savedSameMode -and $Saved.distro -ieq $distro)
    }
    else {
        if ($Bound.ContainsKey('SshHost')) { $sshHost = [string]$Bound['SshHost'] }
        elseif ($savedSameMode -and $Saved.sshHost -ne '') { $sshHost = $Saved.sshHost; $inherited += "VM $sshHost" }
        if ($sshHost -notmatch $SshHostPattern) {
            throw "-SshHost must look like user@address (for example grid@192.168.1.50). Got: '$sshHost'"
        }
        $sameTarget = ($savedSameMode -and $Saved.sshHost -ieq $sshHost)
    }

    $portExplicit = $Bound.ContainsKey('Port')
    if ($portExplicit) { $port = [int]$Bound['Port'] }
    elseif ($sameTarget -and $Saved.port -gt 0) { $port = $Saved.port; if ($port -ne $DefaultPort) { $inherited += "port $port" } }
    else { $port = $DefaultPort }
    if ($port -lt 1 -or $port -gt 65535) { throw "Invalid port: $port" }

    $sshPort = 22
    if ($Bound.ContainsKey('SshPort')) { $sshPort = [int]$Bound['SshPort'] }
    elseif ($sameTarget -and $mode -eq 'ssh') { $sshPort = $Saved.sshPort; if ($sshPort -ne 22) { $inherited += "SSH port $sshPort" } }

    $withNode = $false
    if ($Bound.ContainsKey('WithNode')) { $withNode = [bool]$Bound['WithNode'] }
    elseif ($sameTarget -and $Saved.withNode) { $withNode = $true; $inherited += 'with Node.js' }

    $keepDrives = $false
    if ($mode -eq 'wsl') {
        if ($Bound.ContainsKey('KeepWindowsDrives')) { $keepDrives = [bool]$Bound['KeepWindowsDrives'] }
        elseif ($sameTarget -and $Saved.keepWindowsDrives) { $keepDrives = $true; $inherited += 'Windows drives kept mounted' }
    }

    $createdDistro = ($mode -eq 'wsl' -and $sameTarget -and $Saved.createdDistro)

    if ($null -ne $Saved -and -not $sameTarget) { $warnings += (Get-RetargetWarning $Saved) }

    return @{
        mode              = $mode
        distro            = $distro
        sshHost           = $sshHost
        sshPort           = $sshPort
        port              = $port
        portExplicit      = $portExplicit
        withNode          = $withNode
        keepWindowsDrives = $keepDrives
        createdDistro     = $createdDistro
        sameTarget        = $sameTarget
        inherited         = $inherited
        warnings          = $warnings
    }
}

# Options for vm/provision.sh. --port is only passed when the user asked for a
# port: otherwise provision.sh keeps the one already configured in the VM.
# $ProvisionText is the content of the vm/provision.sh being installed.
function Get-ProvisionArgs($Settings, [string]$ProvisionText) {
    $list = @()
    if ($Settings.portExplicit) { $list += @('--port', [string]$Settings.port) }
    if ($Settings.withNode) { $list += '--with-node' }
    if ($Settings.mode -eq 'wsl' -and $Settings.keepWindowsDrives) {
        if ($ProvisionText.Contains($KeepDrivesOption)) { $list += $KeepDrivesOption }
    }
    return $list
}

# The version of the Cybertron folder $Root; '' when it cannot be read.
function Get-RepoVersion([string]$Root) {
    $file = Join-Path $Root 'server\cybertron\__init__.py'
    if (-not (Test-Path -LiteralPath $file)) { return '' }
    $match = [regex]::Match([string](Get-Content -LiteralPath $file -Raw), '(?m)^__version__ = "([^"\r\n]*)"')
    if (-not $match.Success) { return '' }
    return $match.Groups[1].Value
}

# The commit of the checkout $Root, with -dirty when its files were changed
# since. '' when that cannot be told: no checkout, no git on this PC, or git
# refuses (for example because the folder belongs to another account).
function Get-RepoCommit([string]$Root) {
    if (-not (Test-Path -LiteralPath (Join-Path $Root '.git'))) { return '' }
    if (-not (Get-Command 'git.exe' -ErrorAction SilentlyContinue)) { return '' }
    $head = Invoke-Captured 'git.exe' @('--no-optional-locks', '-C', $Root, 'rev-parse', '--verify', 'HEAD')
    $commit = @($head.Lines | Where-Object { $_ -cmatch '^[0-9a-f]{40}$' })
    if ($head.Code -ne 0 -or $commit.Count -ne 1) { return '' }
    $status = Invoke-Captured 'git.exe' @('--no-optional-locks', '-C', $Root, 'status', '--porcelain', '--untracked-files=normal')
    if ($status.Code -ne 0) { return '' }
    # Invoke-Captured also returns warnings of git; a changed file is "XY name".
    $changed = @($status.Lines | Where-Object { $_ -cmatch '^[ MTADRCU?]{2} \S' })
    if ($changed.Count -gt 0) { return ($commit[0] + '-dirty') }
    return $commit[0]
}

# True when $ProvisionText (a vm/provision.sh, maybe an older one) has $Option.
function Test-ProvisionOption([string]$ProvisionText, [string]$Option) {
    return $ProvisionText.Contains($Option + ')')
}

# Options for vm/provision.sh about versions: the commit (the copy in the VM has
# no .git), this launcher, and --allow-downgrade when the user asked for it. In
# ssh mode they become part of a remote command line: only plain values pass.
function Get-VersionArgs([string]$ProvisionText, [string]$Version, [string]$Commit, [bool]$Downgrade) {
    $list = @()
    if ($Commit -cmatch '^[0-9a-f]{40}(-dirty)?\z' -and (Test-ProvisionOption $ProvisionText '--source-commit')) {
        $list += @('--source-commit', $Commit)
    }
    if ($Version -cmatch '^[0-9][0-9A-Za-z.+-]{0,31}\z' -and (Test-ProvisionOption $ProvisionText '--launcher')) {
        $list += @('--launcher', ('windows:' + $Version))
    }
    if ($Downgrade) {
        if (Test-ProvisionOption $ProvisionText '--allow-downgrade') { $list += '--allow-downgrade' }
        else { Write-Warning 'The vm/provision.sh of this folder is from before the downgrade check: it installs any version, so -AllowDowngrade is not needed.' }
    }
    return $list
}

# All options for the vm/provision.sh of this folder.
function Get-AllProvisionArgs($Settings) {
    $text = [string](Get-Content -LiteralPath (Join-Path $RepoRoot 'vm\provision.sh') -Raw)
    $list = @(Get-ProvisionArgs $Settings $text)
    $list += @(Get-VersionArgs $text (Get-RepoVersion $RepoRoot) (Get-RepoCommit $RepoRoot) ([bool]$AllowDowngrade))
    return $list
}

# ssh mode: the provision.sh option that says who may reach the UI (it has no
# login). The remote shell expands ${SSH_CLIENT%% *} to the address this PC's
# ssh connection comes from; sudo would drop the variable, so it is expanded
# before sudo runs. No quotes on purpose (the value is an IP address, and
# Windows PowerShell mangles embedded double quotes in native arguments).
#   -AllowFrom auto    replace the stored list with this PC
#   -AllowFrom <list>  replace the stored list with <list>
#   (nothing)          keep the stored list; first installation: this PC
function Get-AllowFromOption([string]$Value) {
    if ($Value -eq '') { return '--allow-from-default=${SSH_CLIENT%% *}' }
    if ($Value -eq 'auto') { return '--allow-from=${SSH_CLIENT%% *}' }
    if ($Value -notmatch $AllowFromPattern) {
        throw "-AllowFrom must be 'auto' or a comma separated list of IP addresses / CIDRs (for example 192.168.1.20,192.168.1.0/24)."
    }
    return ('--allow-from=' + $Value)
}

# 'create' | 'remove' | 'none' for the sign-in Startup shortcut. Without
# -Autostart/-NoAutostart an existing shortcut is refreshed, never removed.
function Get-AutostartAction($Bound, [bool]$ShortcutExists) {
    $wantOn = ($Bound.ContainsKey('Autostart') -and [bool]$Bound['Autostart'])
    $wantOff = ($Bound.ContainsKey('NoAutostart') -and [bool]$Bound['NoAutostart'])
    if ($wantOn -and $wantOff) { throw 'Use either -Autostart or -NoAutostart, not both.' }
    if ($wantOff) { return 'remove' }
    if ($wantOn -or $ShortcutExists) { return 'create' }
    return 'none'
}

function Get-TarExcludeArguments {
    $parts = @()
    foreach ($pattern in $TarExcludes) { $parts += ('--exclude ' + $pattern) }
    return ($parts -join ' ')
}

# The folder that is packed for the grid. $Root is a git checkout: a copy, below
# $Stage, of the files git does not ignore, tracked ones and new ones. What git
# ignores can be private, and every program can read the installed code. Any
# other folder, such as a downloaded ZIP: $Root itself. The same, with a warning,
# when git cannot tell. vm/source-files.sh does this on the other systems.
function Get-PackFolder([string]$Root, [string]$Stage) {
    if (-not (Test-Path -LiteralPath (Join-Path $Root '.git'))) { return $Root }
    $names = @()
    if (Get-Command 'git.exe' -ErrorAction SilentlyContinue) {
        # Into a file: a PowerShell 5.1 pipeline would re-encode the names. With
        # --full-name the list shows when git answers for a checkout around $Root,
        # because .git is damaged: the names then start with the way to $Root.
        $listFile = Join-Path $Stage 'files.txt'
        $env:CYBERTRON_LIST = $listFile
        try {
            $code = Invoke-CmdLine 'git.exe --no-optional-locks -c core.fsmonitor=false ls-files -z --full-name --cached --others --exclude-standard > "%CYBERTRON_LIST%"' $Root
        }
        finally { Remove-Item Env:\CYBERTRON_LIST -ErrorAction SilentlyContinue }
        if ($code -eq 0) {
            $names = @([IO.File]::ReadAllText($listFile).Split([char]0) | Where-Object { $_ -ne '' })
        }
    }
    if ($names -notcontains 'vm/provision.sh') {
        Write-Warning 'git cannot list the files of this checkout, so files that git ignores are copied to the grid too. Programs can read them there.'
        return $Root
    }
    $folder = Join-Path $Stage 'files'
    foreach ($name in $names) {
        $relative = $name.Replace('/', '\')
        $from = Join-Path $Root $relative
        # not a tracked file that was deleted, and not a checkout inside this one ("name/")
        if (-not [IO.File]::Exists($from)) { continue }
        # not a link: the copy would be the file it points to, which git may ignore
        if ((Get-Item -LiteralPath $from -Force).LinkType -eq 'SymbolicLink') { continue }
        $to = Join-Path $folder $relative
        [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($to))
        [IO.File]::Copy($from, $to, $true)
    }
    return $folder
}

# ---------------------------------------------------------------------------
# WSL
# ---------------------------------------------------------------------------

# Distribution names out of "wsl -l -q" output (error texts contain spaces;
# distribution names never do).
function Select-DistroNames([string[]]$Lines) {
    $names = @()
    foreach ($line in @($Lines)) {
        if ($null -eq $line) { continue }
        $name = ([string]$line).Trim()
        if ($name -match $NamePattern) { $names += $name }
    }
    return $names
}

function Get-WslDistros {
    return (Select-DistroNames (Invoke-Captured 'wsl.exe' @('-l', '-q')).Lines)
}

function Test-DistroInstalled([string]$Distro) {
    return (@(Get-WslDistros) -contains $Distro)
}

function Get-RunningDistros {
    return (Select-DistroNames (Invoke-Captured 'wsl.exe' @('-l', '--running', '-q')).Lines)
}

# First version number in "wsl --version" output (the label is localised;
# the WSL version is always the first line). $null when there is none.
function ConvertFrom-WslVersionText([string[]]$Lines) {
    foreach ($line in @($Lines)) {
        if ($null -eq $line) { continue }
        if (([string]$line) -match '(\d+)\.(\d+)\.(\d+)') {
            return (New-Object System.Version([int]$Matches[1], [int]$Matches[2], [int]$Matches[3]))
        }
    }
    return $null
}

function Get-WslVersion {
    $result = Invoke-Captured 'wsl.exe' @('--version')
    if ($result.Code -ne 0) { return $null }
    return (ConvertFrom-WslVersionText $result.Lines)
}

function Test-WslSupportsName($Version) {
    if ($null -eq $Version) { return $false }
    return ($Version -ge $MinWslForName)
}

function Invoke-WslCaptured([string]$Distro, [string[]]$Command) {
    return Invoke-Captured 'wsl.exe' (@('-d', $Distro, '-u', 'root', '--exec') + $Command)
}

function Stop-ForMissingWsl {
    if (Test-IsAdmin) {
        Write-Step 'Installing / updating WSL itself'
        [void](Invoke-Streamed 'wsl.exe' @('--install', '--no-distribution'))
        Stop-Install (@(
            'WSL itself was just installed or updated (see the output above).',
            'Restart Windows, then run this installer again (no administrator needed).',
            "If this message comes back, run 'wsl --update' and check that virtualization is enabled in the BIOS/UEFI."
        ) -join "`n")
    }
    Stop-Install (@(
        'WSL is not installed on this PC, or it is too old ("wsl --version" does not work).',
        'It needs administrator rights once:',
        '  1. Open "Windows PowerShell" with "Run as administrator".',
        '  2. Run:  wsl --install --no-distribution      (or: wsl --update)',
        '  3. Restart Windows.',
        '  4. Run this installer again (no administrator needed).'
    ) -join "`n")
}

# Installs a distribution from the Microsoft catalog under its catalog name.
function Install-CatalogDistro([string]$Distro = 'Ubuntu-24.04') {
    $code = Invoke-Streamed 'wsl.exe' @('--install', '-d', $Distro, '--no-launch')
    if ($code -ne 0) {
        if (-not (Test-IsAdmin)) {
            Stop-Install (@(
                "wsl --install failed (exit code $code).",
                'If WSL itself is not installed yet, it needs administrator rights once:',
                '  1. Open "Windows PowerShell" with "Run as administrator".',
                '  2. Run:  wsl --install --no-distribution',
                '  3. Restart Windows.',
                '  4. Run this installer again (no administrator needed).'
            ) -join "`n")
        }
        Stop-Install "wsl --install failed (exit code $code). Run 'wsl --update', restart Windows and try again."
    }
    if (Test-DistroInstalled $Distro) { return }

    # Store-packaged distributions are only registered on first launch.
    if ($Distro -eq 'Ubuntu-24.04') {
        $launcher = Join-Path $env:LOCALAPPDATA 'Microsoft\WindowsApps\ubuntu2404.exe'
        if (Test-Path $launcher) {
            Write-Note 'Registering the distribution (first launch, no user account is created)'
            [void](Invoke-Streamed $launcher @('install', '--root'))
        }
    }
    if (Test-DistroInstalled $Distro) { return }

    Stop-Install (@(
        "WSL reported success but '$Distro' is not registered yet.",
        'This normally means Windows must restart to finish enabling WSL.',
        'Restart Windows, then run this installer again.'
    ) -join "`n")
}

# Creates the distribution $Name from Ubuntu 24.04 without ever touching a
# distribution that already exists.
function New-GridDistro([string]$Name, $WslVersion) {
    if ($Name -ieq $BaseDistro) {
        Write-Step "Installing WSL distribution $BaseDistro (downloads about 500 MB)"
        Install-CatalogDistro $BaseDistro
        return
    }

    if (Test-WslSupportsName $WslVersion) {
        Write-Step "Creating the dedicated WSL distribution '$Name' (Ubuntu 24.04, downloads about 500 MB)"
        $code = Invoke-Streamed 'wsl.exe' @('--install', '-d', $BaseDistro, '--name', $Name, '--no-launch')
        if (Test-DistroInstalled $Name) { return }
        Write-Note "'wsl --install --name' did not create '$Name' (exit code $code); trying export/import instead"
    }

    # Older WSL: install the catalog distribution, copy it under our own name
    # and remove the temporary original. Only allowed when the catalog name is
    # free, because the original is unregistered afterwards.
    if (Test-DistroInstalled $BaseDistro) {
        Stop-Install (@(
            "Cybertron wants its own WSL distribution called '$Name', but this version of WSL can only create it",
            "through '$BaseDistro', which already exists on this PC and will not be touched.",
            'Do one of these:',
            "  - Update WSL ('wsl --update', needs WSL 2.4.4 or later), then run this installer again. (recommended)",
            "  - Install Cybertron into your existing distribution on purpose:  -Distro $BaseDistro -Force",
            '    (programs then live inside that distribution, next to your own files)'
        ) -join "`n")
    }
    Write-Step "Creating the dedicated WSL distribution '$Name' (Ubuntu 24.04, downloads about 500 MB)"
    Install-CatalogDistro $BaseDistro
    $tar = Join-Path $env:TEMP ('cybertron-base-' + [Guid]::NewGuid().ToString('N') + '.tar')
    $target = Join-Path $AppDir 'distro'
    try {
        Write-Note "Copying $BaseDistro to '$Name' (wsl --export / --import)"
        $code = Invoke-Streamed 'wsl.exe' @('--export', $BaseDistro, $tar)
        if ($code -ne 0) { Stop-Install "wsl --export $BaseDistro failed (exit code $code)." }
        if (-not (Test-Path -LiteralPath $target)) { [void](New-Item -ItemType Directory -Path $target -Force) }
        $code = Invoke-Streamed 'wsl.exe' @('--import', $Name, $target, $tar, '--version', '2')
        if ($code -ne 0) { Stop-Install "wsl --import $Name failed (exit code $code). Enable virtualization in the BIOS/UEFI and run 'wsl --update'." }
    }
    finally {
        Remove-Item -LiteralPath $tar -Force -ErrorAction SilentlyContinue
        # Created by this function a moment ago (it did not exist before).
        [void](Invoke-Captured 'wsl.exe' @('--unregister', $BaseDistro))
    }
    if (-not (Test-DistroInstalled $Name)) {
        Stop-Install "The distribution '$Name' is not registered after the import. Run 'wsl --update', restart Windows and try again."
    }
}

function Set-DistroVersion2([string]$Distro) {
    $result = Invoke-Captured 'wsl.exe' @('-l', '-v')
    foreach ($line in $result.Lines) {
        $pattern = '^\s*\*?\s*' + [regex]::Escape($Distro) + '\s+\S+\s+(\d)\s*$'
        if ($line -match $pattern) {
            if ($Matches[1] -eq '1') {
                Write-Step "Converting $Distro to WSL 2"
                $code = Invoke-Streamed 'wsl.exe' @('--set-version', $Distro, '2')
                if ($code -ne 0) {
                    Stop-Install "Could not convert $Distro to WSL 2 (exit code $code). Enable virtualization in the BIOS/UEFI and run 'wsl --update'."
                }
            }
            return
        }
    }
}

function Test-WslSystemd([string]$Distro) {
    $result = Invoke-WslCaptured $Distro @('test', '-d', '/run/systemd/system')
    return ($result.Code -eq 0)
}

function Test-InDistro([string]$Distro, [string]$Flag, [string]$Path) {
    return ((Invoke-WslCaptured $Distro @('test', $Flag, $Path)).Code -eq 0)
}

# wsl.conf changes apply when the distribution starts again.
function Restart-Distro([string]$Distro) {
    Write-Note "Restarting $Distro so the new /etc/wsl.conf applies"
    [void](Invoke-Captured 'wsl.exe' @('--terminate', $Distro))
    Start-Sleep -Seconds 8
    if (Test-WslSystemd $Distro) { return }
    # --terminate is normally enough; some WSL versions only re-read wsl.conf
    # after a full shutdown. That stops EVERY distribution, so it is only done
    # when nothing else is running.
    $others = @(Get-RunningDistros | Where-Object { $_ -ine $Distro })
    if ($others.Count -gt 0) {
        Stop-Install (@(
            "systemd is still not running in $Distro. WSL has to be shut down completely for the change to apply,",
            "but other distributions are running: $($others -join ', ').",
            'Save your work there, then run:',
            '    wsl --shutdown',
            'and run this installer again.'
        ) -join "`n")
    }
    Write-Note 'systemd is still not running; shutting WSL down completely (wsl --shutdown; nothing else is running)'
    [void](Invoke-Captured 'wsl.exe' @('--shutdown'))
    Start-Sleep -Seconds 8
    [void](Test-WslSystemd $Distro)
}

# Stops with an explanation unless $Distro may be provisioned: it is ours
# (marker), it already contains Cybertron, or the user said -Force.
function Assert-DistroUsable([string]$Distro, [bool]$Forced) {
    $probe = Invoke-WslCaptured $Distro @('true')
    if ($probe.Code -ne 0) {
        Stop-Install (@(
            "Cannot start $Distro (exit code $($probe.Code)):",
            $probe.Text,
            "Try 'wsl --update', make sure virtualization is enabled in the BIOS/UEFI, then run again."
        ) -join "`n")
    }
    if (Test-InDistro $Distro '-e' $DedicatedMarker) {
        Write-Note "$Distro is Cybertron's own distribution"
        return
    }
    if (Test-InDistro $Distro '-d' '/etc/cybertron') {
        Write-Note "$Distro already contains Cybertron: updating it"
        return
    }
    $what = @(
        '  - Linux accounts for the programs (program-*), a "cybertron" service account and a sudoers rule',
        '  - systemd units, an nftables firewall table, a desktop (XFCE), VNC and a browser (extra apt source)',
        '  - systemd is enabled in /etc/wsl.conf; Windows drives (/mnt/c) and Windows interop are switched OFF',
        '    in it (keep them with -KeepWindowsDrives, which lets every program read and write your Windows files)',
        '  - the distribution is restarted (open sessions in it are closed) and converted to WSL 2 if needed'
    )
    if (-not $Forced) {
        Stop-Install ((@(
            "The WSL distribution '$Distro' already exists and was not created by Cybertron.",
            'Nothing was changed. Installing into it would add, inside that distribution:'
        ) + $what + @(
            '',
            "Recommended: let Cybertron use its own distribution (run the installer without -Distro, or with -Distro $DefaultDistro).",
            "To really use '$Distro', run the installer again with:  -Distro $Distro -Force"
        )) -join "`n")
    }
    Write-Warning "Installing into the existing distribution '$Distro' because -Force was given. This adds:"
    foreach ($line in $what) { Write-Host $line -ForegroundColor Yellow }
}

# Streams the repository and the bootstrap into the distribution over stdin
# (no /mnt/c, no wslpath: works with the Windows drives unmounted).
function Send-RepoToDistro([string]$Distro) {
    $stage = Join-Path $env:TEMP ('cybertron-install-' + [Guid]::NewGuid().ToString('N'))
    [void](New-Item -ItemType Directory -Path $stage)
    try {
        $env:CYBERTRON_TAR = Join-Path $stage 'cybertron-src.tar'
        $env:CYBERTRON_BOOT = Join-Path $stage 'cybertron-bootstrap.sh'
        Write-UnixFile $env:CYBERTRON_BOOT $BootstrapScript

        # tar.exe runs inside the packed folder and writes to stdout: it never sees a path.
        $code = Invoke-CmdLine ('tar.exe -cf - ' + (Get-TarExcludeArguments) + ' . > "%CYBERTRON_TAR%"') (Get-PackFolder $RepoRoot $stage)
        if ($code -ne 0) { Stop-Install "tar failed (exit code $code)." }

        [void](Invoke-WslCaptured $Distro @('rm', '-rf', $LinuxWork, $LinuxBootstrap))
        $made = Invoke-WslCaptured $Distro @('mkdir', '-m', '700', $LinuxWork)
        if ($made.Code -ne 0) { Stop-Install ("Cannot create $LinuxWork inside ${Distro}:`n" + $made.Text) }

        $prefix = 'wsl.exe -d ' + $Distro + ' -u root --exec '
        $code = Invoke-CmdLine ($prefix + 'tar -xf - -C ' + $LinuxWork + ' --no-same-owner --no-same-permissions < "%CYBERTRON_TAR%"') $stage
        if ($code -ne 0) { Stop-Install "Copying the repository into $Distro failed (tar exit code $code)." }
        $code = Invoke-CmdLine ($prefix + 'dd of=' + $LinuxBootstrap + ' status=none < "%CYBERTRON_BOOT%"') $stage
        if ($code -ne 0) { Stop-Install "Copying the bootstrap script into $Distro failed (exit code $code)." }
    }
    finally {
        Remove-Item Env:\CYBERTRON_TAR -ErrorAction SilentlyContinue
        Remove-Item Env:\CYBERTRON_BOOT -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Invoke-WslProvision([string]$Distro, [string[]]$ProvisionArgs) {
    Send-RepoToDistro $Distro
    $command = @('-d', $Distro, '-u', 'root', '--exec', 'bash', $LinuxBootstrap, 'staged', $LinuxWork) + $ProvisionArgs
    $code = Invoke-Streamed 'wsl.exe' $command
    [void](Invoke-WslCaptured $Distro @('rm', '-rf', $LinuxWork, $LinuxBootstrap))
    return $code
}

# provision.sh switches the Windows drives and interop off in /etc/wsl.conf.
# Make sure that is really in effect before programs can run.
function Complete-WslLockdown([string]$Distro, $Settings) {
    if ($Settings.keepWindowsDrives) {
        Write-Warning 'Windows drives and Windows interop stay available inside the distribution (-KeepWindowsDrives): every program can read and WRITE your Windows files and start Windows apps as you.'
        return
    }
    $configured = Invoke-WslCaptured $Distro @('grep', '-qiE', '^[[:space:]]*appendWindowsPath[[:space:]]*=[[:space:]]*false', '/etc/wsl.conf')
    if ($configured.Code -ne 0) {
        Write-Warning (@(
            "This version of vm/provision.sh did not switch off the Windows drives / interop in /etc/wsl.conf of $Distro.",
            'Until that is done every program can read and WRITE your Windows files (/mnt/c) and start Windows apps as you.',
            "To lock it down by hand: add  [automount] enabled=false  and  [interop] enabled=false  to /etc/wsl.conf, then 'wsl --terminate $Distro'."
        ) -join "`n")
        return
    }
    for ($attempt = 0; $attempt -lt 2; $attempt++) {
        # WSL 3 keeps the interop handler registered whatever wsl.conf says:
        # gridctl switches it off in the kernel (also done at every boot).
        [void](Invoke-WslCaptured $Distro @('/opt/cybertron/vm/gridctl', 'wsl-lockdown'))
        $drives = ((Invoke-WslCaptured $Distro @('grep', '-q', 'drvfs', '/proc/mounts')).Code -eq 0)
        $interop = ((Invoke-WslCaptured $Distro @('grep', '-qsx', 'enabled', '/proc/sys/fs/binfmt_misc/WSLInterop', '/proc/sys/fs/binfmt_misc/WSLInterop-late')).Code -eq 0)
        if (-not $drives -and -not $interop) {
            Write-Note 'Windows drives are not mounted and Windows interop is off inside the distribution'
            return
        }
        if ($attempt -eq 0) {
            Write-Note "Restarting $Distro so the Windows-drive / interop lock-down takes effect"
            [void](Invoke-Captured 'wsl.exe' @('--terminate', $Distro))
            Start-Sleep -Seconds 8
        }
    }
    Write-Warning "Windows drives or interop are still active inside $Distro. Run 'wsl --shutdown' once (this stops all WSL distributions), then start Cybertron again."
}

function Get-WslServerPort([string]$Distro, [int]$Fallback) {
    $result = Invoke-WslCaptured $Distro @('sed', '-n', 's/^CYBERTRON_PORT=//p', '/etc/cybertron/cybertron.env')
    if ($result.Code -eq 0 -and $result.Lines.Count -gt 0) {
        return (ConvertTo-PortNumber $result.Lines[$result.Lines.Count - 1] $Fallback)
    }
    return $Fallback
}

function Install-ViaWsl($Settings) {
    $distro = $Settings.distro
    foreach ($tool in @('wsl.exe', 'tar.exe')) {
        if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
            Stop-Install "$tool was not found. Cybertron needs Windows 10 version 2004 (build 19041) or later, or Windows 11."
        }
    }
    if ($RepoRoot.StartsWith('\\')) {
        Stop-Install "The Cybertron folder is on a network path ($RepoRoot). Copy it to a local drive (for example C:\Cybertron) and run the installer from there."
    }

    Write-Step 'Checking WSL'
    $wslVersion = Get-WslVersion
    if ($null -ne $wslVersion) { Write-Note "WSL version $wslVersion" }
    $created = $Settings.createdDistro
    if (Test-DistroInstalled $distro) {
        # Before anything is changed (also before a WSL 1 -> 2 conversion).
        Assert-DistroUsable $distro ([bool]$Force)
    }
    else {
        if ($null -eq $wslVersion) { Stop-ForMissingWsl }
        New-GridDistro $distro $wslVersion
        $probe = Invoke-WslCaptured $distro @('touch', $DedicatedMarker)
        if ($probe.Code -ne 0) {
            Stop-Install (@(
                "Cannot start $distro (exit code $($probe.Code)):",
                $probe.Text,
                "Try 'wsl --update', make sure virtualization is enabled in the BIOS/UEFI, then run again."
            ) -join "`n")
        }
        $created = $true
    }
    if (Test-InDistro $distro '-e' $DedicatedMarker) { $created = $true }
    Set-DistroVersion2 $distro

    # The target is settled: remember it now so that a re-run after a failed
    # provisioning continues with the same distribution and options.
    $result = @{
        mode = 'wsl'; distro = $distro; sshHost = ''; sshPort = 22; address = 'localhost'; port = $Settings.port
        withNode = $Settings.withNode; keepWindowsDrives = $Settings.keepWindowsDrives; createdDistro = $created
    }
    Save-GridConfig $result

    Write-Step 'Copying Cybertron into the distribution and provisioning it'
    Write-Note 'First run downloads a desktop, VNC and a browser: 5-15 minutes.'
    $provisionArgs = @(Get-AllProvisionArgs $Settings)
    if ($Settings.keepWindowsDrives -and -not ($provisionArgs -contains $KeepDrivesOption)) {
        Write-Warning "This version of vm/provision.sh has no $KeepDrivesOption option; -KeepWindowsDrives is ignored."
    }

    $code = Invoke-WslProvision $distro $provisionArgs
    if ($code -eq 3) {
        # provision.sh enabled systemd in /etc/wsl.conf; it applies after a restart.
        Restart-Distro $distro
        $code = Invoke-WslProvision $distro $provisionArgs
        if ($code -eq 3) {
            Stop-Install (@(
                'systemd does not start inside WSL.',
                "Update WSL with 'wsl --update' (version 0.67.6 or later is required), run 'wsl --shutdown' and try again."
            ) -join "`n")
        }
    }
    if ($code -ne 0) {
        Stop-Install "Provisioning failed (exit code $code). The error is in the output above; fixing it and re-running this installer is safe."
    }

    Complete-WslLockdown $distro $Settings

    $result.port = Get-WslServerPort $distro $Settings.port
    return $result
}

# ---------------------------------------------------------------------------
# SSH (Hyper-V / VMware / VirtualBox / Parallels VM)
# ---------------------------------------------------------------------------

function Install-ViaSsh($Settings) {
    $sshHost = $Settings.sshHost
    $sshPort = [string]$Settings.sshPort
    foreach ($tool in @('ssh.exe', 'scp.exe', 'tar.exe')) {
        if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
            Stop-Install "$tool was not found. Install the 'OpenSSH Client' optional feature (Settings > Apps > Optional features); tar.exe ships with Windows 10 1803 and later."
        }
    }
    if ($RepoRoot.StartsWith('\\')) {
        Stop-Install "The Cybertron folder is on a network path ($RepoRoot). Copy it to a local drive (for example C:\Cybertron) and run the installer from there."
    }
    $address = $sshHost.Split('@')[1]
    $provisionArgs = @(Get-AllProvisionArgs $Settings)
    $allowOption = Get-AllowFromOption $AllowFrom

    Write-Step 'Packing the repository'
    $stage = Join-Path $env:TEMP ('cybertron-install-' + [Guid]::NewGuid().ToString('N'))
    [void](New-Item -ItemType Directory -Path $stage)
    try {
        $env:CYBERTRON_TAR = Join-Path $stage 'cybertron-src.tgz'
        Write-UnixFile (Join-Path $stage 'cybertron-bootstrap.sh') $BootstrapScript
        $code = Invoke-CmdLine ('tar.exe -czf - ' + (Get-TarExcludeArguments) + ' . > "%CYBERTRON_TAR%"') (Get-PackFolder $RepoRoot $stage)
        if ($code -ne 0) { Stop-Install "tar failed (exit code $code)." }

        Write-Step "Copying to $sshHost (you may be asked for the VM password)"
        Push-Location -LiteralPath $stage
        try {
            # Relative names: scp would read "C:\..." as a remote host called C.
            $code = Invoke-Streamed 'scp.exe' @('-P', $sshPort, 'cybertron-src.tgz', 'cybertron-bootstrap.sh', ($sshHost + ':'))
        }
        finally {
            Pop-Location
        }
        if ($code -ne 0) {
            Stop-Install (@(
                "scp to $sshHost failed (exit code $code).",
                'Check that the VM is running, that "sudo apt install openssh-server" was done in it,',
                "and that 'ssh -p $sshPort $sshHost' works from this PowerShell window."
            ) -join "`n")
        }

        $result = @{
            mode = 'ssh'; distro = ''; sshHost = $sshHost; sshPort = $Settings.sshPort; address = $address; port = $Settings.port
            withNode = $Settings.withNode; keepWindowsDrives = $false; createdDistro = $false
        }
        # The VM is reachable: remember it for re-runs even if provisioning fails.
        Save-GridConfig $result

        Write-Step 'Provisioning the VM (you may be asked for the sudo password)'
        Write-Note 'First run downloads a desktop, VNC and a browser: 5-15 minutes.'
        $remote = 'sudo bash ./cybertron-bootstrap.sh tgz ./cybertron-src.tgz ' + $allowOption + ' ' + ($provisionArgs -join ' ') + ' ; rc=$? ; rm -f ./cybertron-bootstrap.sh ./cybertron-src.tgz ; exit $rc'
        $code = Invoke-Streamed 'ssh.exe' @('-t', '-p', $sshPort, $sshHost, $remote)
        if ($code -eq 3) {
            Stop-Install 'systemd is not running in that machine. Cybertron needs a normal Ubuntu 24.04 VM (not a container).'
        }
        if ($code -ne 0) {
            Stop-Install "Provisioning failed (exit code $code). The error is in the output above; fixing it and re-running this installer is safe."
        }
    }
    finally {
        Remove-Item Env:\CYBERTRON_TAR -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
    }
    return $result
}

# ---------------------------------------------------------------------------
# Windows side: launcher, config, shortcuts
# ---------------------------------------------------------------------------

function ConvertTo-ConfigObject($Settings) {
    return (New-Object PSObject -Property @{
        mode              = [string]$Settings.mode
        distro            = [string]$Settings.distro
        sshHost           = [string]$Settings.sshHost
        sshPort           = [int]$Settings.sshPort
        address           = [string]$Settings.address
        port              = [int]$Settings.port
        withNode          = [bool]$Settings.withNode
        keepWindowsDrives = [bool]$Settings.keepWindowsDrives
        createdDistro     = [bool]$Settings.createdDistro
    })
}

function Save-GridConfig($Settings) {
    if (-not (Test-Path -LiteralPath $AppDir)) { [void](New-Item -ItemType Directory -Path $AppDir -Force) }
    ((ConvertTo-ConfigObject $Settings) | ConvertTo-Json) | Set-Content -LiteralPath $ConfigPath -Encoding ASCII
}

function New-GridShortcut([string]$Path, [string]$Arguments, [string]$Description) {
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($Path)
    $shortcut.TargetPath = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $shortcut.Arguments = $Arguments
    $shortcut.WorkingDirectory = $AppDir
    $shortcut.Description = $Description
    $shortcut.WindowStyle = 7
    $icon = Join-Path $AppDir 'cybertron.ico'
    if (Test-Path -LiteralPath $icon) {
        $shortcut.IconLocation = $icon + ',0'
    }
    else {
        $shortcut.IconLocation = (Join-Path $env:SystemRoot 'System32\shell32.dll') + ',18'
    }
    $shortcut.Save()
}

# '' for a folder this account does not have (service accounts, broken
# folder redirection).
function Get-ShortcutPath([string]$Folder, [string]$Name) {
    $directory = [Environment]::GetFolderPath($Folder)
    if ([string]::IsNullOrEmpty($directory)) { return '' }
    return (Join-Path $directory $Name)
}

function Get-ShortcutPaths {
    return @{
        desktop  = Get-ShortcutPath 'Desktop' 'Cybertron.lnk'
        programs = Get-ShortcutPath 'Programs' 'Cybertron.lnk'
        startup  = Get-ShortcutPath 'Startup' 'Cybertron (background).lnk'
    }
}

function Install-WindowsSide($Settings) {
    Write-Step 'Installing the Windows launcher'
    if (-not (Test-Path -LiteralPath $AppDir)) { [void](New-Item -ItemType Directory -Path $AppDir -Force) }
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'Start-Cybertron.ps1') -Destination (Join-Path $AppDir 'Start-Cybertron.ps1') -Force
    $iconSource = Join-Path $PSScriptRoot 'cybertron.ico'
    if (Test-Path -LiteralPath $iconSource) { Copy-Item -LiteralPath $iconSource -Destination (Join-Path $AppDir 'cybertron.ico') -Force }

    Save-GridConfig $Settings
    Write-Note "Settings saved to $ConfigPath"

    $launcher = Join-Path $AppDir 'Start-Cybertron.ps1'
    $arguments = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $launcher + '"'
    try {
        $paths = Get-ShortcutPaths
        $hasStartup = ($paths.startup -ne '' -and (Test-Path -LiteralPath $paths.startup))
        $action = Get-AutostartAction $BoundParameters $hasStartup
        if ($action -eq 'remove' -and $hasStartup) {
            Remove-Item -LiteralPath $paths.startup -Force -ErrorAction SilentlyContinue
            Write-Note 'Sign-in autostart removed'
        }
        if ($NoShortcuts) { return }
        foreach ($key in @('desktop', 'programs')) {
            if ($paths[$key] -ne '') { New-GridShortcut $paths[$key] $arguments 'Open Cybertron' }
        }
        Write-Note 'Created Desktop and Start Menu shortcuts'
        if ($action -eq 'create' -and $paths.startup -ne '') {
            New-GridShortcut $paths.startup ($arguments + ' -NoBrowser') 'Start the Cybertron VM at sign-in'
            Write-Note 'Cybertron starts in the background when you sign in (remove with -NoAutostart)'
        }
    }
    catch {
        Write-Warning ("Could not create shortcuts: " + $_.Exception.Message)
        Write-Warning ("Start Cybertron with: powershell -ExecutionPolicy Bypass -File `"$launcher`"")
    }
}

# ---------------------------------------------------------------------------
# Use GPU: the files of its Windows side. Nothing else of it is installed here:
# that happens when somebody turns it on in Settings.
# ---------------------------------------------------------------------------

$GpuScript = 'Cybertron-Gpu.ps1'
$GpuShare = Join-Path $AppDir 'gpu-share'
# Exactly these folders, one level each, and only files of these kinds.
$GpuCode = @(
    @{ from = 'common\cybertron_common'; to = 'hostgpu\cybertron_common'; only = @('__init__.py', 'hostgpu.py') },
    @{ from = 'hostgpu\cybertron_hostgpu'; to = 'hostgpu\cybertron_hostgpu'; only = @('*.py', '*.in') },
    @{ from = 'hostgpu\cybertron_hostgpu\backends'; to = 'hostgpu\cybertron_hostgpu\backends'; only = @('*.py') }
)

# The script of this folder, not the installed one, so that it is also there
# when the installed files are gone. Returns its exit code.
function Invoke-GpuScript([string[]]$Words) {
    if (-not (Test-Path -LiteralPath (Join-Path $AppDir 'gpu'))) { return 0 }      # its helper never ran
    $script = Join-Path $PSScriptRoot $GpuScript
    if (-not (Test-Path -LiteralPath $script)) { return 0 }
    $powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    return (Invoke-Streamed $powershell (@('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $script) + $Words))
}

function Get-GpuShareFiles {
    $files = @()
    foreach ($part in $GpuCode) {
        $folder = Join-Path $RepoRoot $part.from
        if (-not (Test-Path -LiteralPath $folder)) { continue }
        foreach ($file in @(Get-ChildItem -LiteralPath $folder -Force | Where-Object { -not $_.PSIsContainer })) {
            $wanted = @($part.only | Where-Object { $file.Name -like $_ }).Count -gt 0
            if ($wanted) { $files += @{ from = $file.FullName; to = (Join-Path $part.to $file.Name) } }
        }
    }
    foreach ($name in @('gpu-install.json', 'gpu-models.json')) { $files += @{ from = (Join-Path $PSScriptRoot $name); to = (Join-Path 'hostgpu' $name) } }
    $files += @{ from = (Join-Path $PSScriptRoot 'gpu-distro.sh'); to = 'gpu-distro.sh' }
    return $files
}

function Remove-GpuFiles {
    Remove-Item -LiteralPath (Join-Path $AppDir $GpuScript) -Force -ErrorAction SilentlyContinue
    # Only our own copies are in this folder: no data, no disk of a distribution.
    Remove-Item -LiteralPath $GpuShare -Recurse -Force -ErrorAction SilentlyContinue
}

function Install-GpuFiles {
    $missing = @(@($GpuScript, 'gpu-distro.sh', 'gpu-install.json', 'gpu-models.json') | Where-Object { -not (Test-Path -LiteralPath (Join-Path $PSScriptRoot $_)) })
    if ($missing.Count -gt 0 -or -not (Test-Path -LiteralPath (Join-Path $RepoRoot 'hostgpu\cybertron_hostgpu'))) {
        Write-Note 'This folder has no GPU part: the switch "Use GPU" in Settings stays unavailable'
        return
    }
    Remove-GpuFiles
    foreach ($file in @(Get-GpuShareFiles)) {
        $target = Join-Path $GpuShare $file.to
        [void](New-Item -ItemType Directory -Path (Split-Path -Parent $target) -Force)
        Copy-Item -LiteralPath $file.from -Destination $target -Force
    }
    Write-UnixFile (Join-Path $GpuShare 'VERSION') ([string](Get-RepoVersion $RepoRoot))
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $GpuScript) -Destination (Join-Path $AppDir $GpuScript) -Force
}

# ---------------------------------------------------------------------------
# Uninstall
# ---------------------------------------------------------------------------

function Stop-GridKeepAlive {
    if (-not (Test-Path -LiteralPath $KeepAlivePidFile)) { return }
    $first = (Get-Content -LiteralPath $KeepAlivePidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    $id = 0
    if ([int]::TryParse(([string]$first).Trim(), [ref]$id)) {
        $process = Get-Process -Id $id -ErrorAction SilentlyContinue
        if ($null -ne $process -and $process.ProcessName -eq 'wsl') {
            Stop-Process -Id $id -Force -ErrorAction SilentlyContinue
        }
    }
    Remove-Item -LiteralPath $KeepAlivePidFile -Force -ErrorAction SilentlyContinue
}

function Remove-WindowsSide {
    Write-Step 'Removing the Windows launcher, settings and shortcuts'
    $paths = Get-ShortcutPaths
    foreach ($key in @('desktop', 'programs', 'startup')) {
        if ($paths[$key] -ne '') { Remove-Item -LiteralPath $paths[$key] -Force -ErrorAction SilentlyContinue }
    }
    foreach ($name in @('Start-Cybertron.ps1', 'cybertron.ico', 'config.json', 'keepalive.pid')) {
        Remove-Item -LiteralPath (Join-Path $AppDir $name) -Force -ErrorAction SilentlyContinue
    }
    # The folder may still hold the disk of the distribution (distro\ext4.vhdx):
    # only empty folders are removed.
    foreach ($folder in @((Join-Path $AppDir 'distro'), $AppDir)) {
        if ((Test-Path -LiteralPath $folder) -and @(Get-ChildItem -LiteralPath $folder -Force).Count -eq 0) {
            Remove-Item -LiteralPath $folder -Force -ErrorAction SilentlyContinue
        }
    }
}

function Uninstall-FromWsl($Settings) {
    $distro = $Settings.distro
    if (-not (Get-Command 'wsl.exe' -ErrorAction SilentlyContinue) -or -not (Test-DistroInstalled $distro)) {
        Write-Note "The WSL distribution '$distro' does not exist (anymore): nothing to remove inside WSL"
        return
    }
    $dedicated = ($Settings.createdDistro -or (Test-InDistro $distro '-e' $DedicatedMarker))
    if ($RemoveDistro) {
        if (-not $dedicated) {
            Stop-Install (@(
                "'$distro' was not created by the Cybertron installer, so -RemoveDistro will not delete it.",
                'Run -Uninstall without -RemoveDistro to remove only Cybertron from inside it.'
            ) -join "`n")
        }
        Write-Step "Deleting the WSL distribution '$distro' with everything in it"
        [void](Invoke-Captured 'wsl.exe' @('--terminate', $distro))
        $code = Invoke-Streamed 'wsl.exe' @('--unregister', $distro)
        if ($code -ne 0) { Stop-Install "wsl --unregister $distro failed (exit code $code)." }
        return
    }

    Write-Step "Removing Cybertron from inside '$distro'"
    $script = '/opt/cybertron/vm/provision.sh'
    $supported = ((Invoke-WslCaptured $distro @('grep', '-qs', '-e', '--uninstall', $script)).Code -eq 0)
    $problem = ''
    if (-not $supported) {
        if (Test-InDistro $distro '-d' '/etc/cybertron') { $problem = "The Cybertron version installed in '$distro' has no uninstaller ($script --uninstall)." }
        else { Write-Note 'Cybertron is not installed inside it' }
    }
    else {
        $code = Invoke-Streamed 'wsl.exe' @('-d', $distro, '-u', 'root', '--exec', 'bash', $script, '--uninstall')
        if ($code -ne 0) { $problem = "The Linux-side uninstaller failed (exit code $code); see the output above." }
    }
    if ($problem -ne '') {
        $hint = ''
        if ($dedicated) { $hint = "`n'$distro' is Cybertron's own distribution: -Uninstall -RemoveDistro deletes it completely." }
        if (-not $Force) {
            Stop-Install ($problem + $hint + "`nNothing was removed on the Windows side. To remove the Windows side anyway, add -Force.")
        }
        Write-Warning ($problem + $hint)
    }
    elseif ($dedicated) {
        Write-Note "The (now empty) distribution '$distro' is kept. Delete it with:  wsl --unregister $distro"
    }
    # Our own distribution has nothing left to run; a personal one is left alone.
    if ($dedicated) { [void](Invoke-Captured 'wsl.exe' @('--terminate', $distro)) }
}

function Uninstall-FromSsh($Settings) {
    Write-Step "Removing Cybertron from the VM $($Settings.sshHost) (you may be asked for the VM and sudo passwords)"
    $problem = ''
    if (-not (Get-Command 'ssh.exe' -ErrorAction SilentlyContinue)) {
        $problem = 'ssh.exe was not found.'
    }
    else {
        $code = Invoke-Streamed 'ssh.exe' @('-t', '-p', [string]$Settings.sshPort, $Settings.sshHost, 'sudo bash /opt/cybertron/vm/provision.sh --uninstall')
        if ($code -ne 0) { $problem = "The Linux-side uninstaller failed or is not available in the installed version (exit code $code)." }
    }
    if ($problem -ne '') {
        $manual = "In the VM, run:  sudo bash /opt/cybertron/vm/provision.sh --uninstall   (or simply delete the VM)."
        if (-not $Force) {
            Stop-Install ($problem + "`n" + $manual + "`nNothing was removed on the Windows side. To remove the Windows side anyway, add -Force.")
        }
        Write-Warning ($problem + "`n" + $manual)
    }
}

function Invoke-Uninstall($Saved) {
    if ($null -eq $Saved -and -not $BoundParameters.ContainsKey('Distro') -and -not $BoundParameters.ContainsKey('SshHost')) {
        Write-Note "No saved settings in $ConfigPath; assuming the default WSL distribution '$DefaultDistro'"
    }
    $settings = Resolve-InstallSettings $BoundParameters $Saved
    Write-Host 'CYBERTRON uninstaller' -ForegroundColor Cyan
    # Off first, while the grid can still be told.
    if ((Invoke-GpuScript @('-Mode', 'end')) -ne 0) { Write-Warning 'Use GPU could not be ended (see above).' }
    Stop-GridKeepAlive
    if ($settings.mode -eq 'wsl') { Uninstall-FromWsl $settings } else { Uninstall-FromSsh $settings }
    # Only now: the lines above may refuse. -RemoveDistro is the one answer for both
    # distributions Cybertron made, and the script removes its own one only.
    $words = @('-Mode', 'uninstall')
    if ($RemoveDistro) { $words += '-RemoveData' }
    if ((Invoke-GpuScript $words) -ne 0) { Write-Warning 'Use GPU could not be removed completely (see above). Restart Windows and run this again.' }
    Remove-GpuFiles
    Remove-WindowsSide
    Write-Host ''
    Write-Host 'CYBERTRON was removed.' -ForegroundColor Cyan
    if (Test-Path -LiteralPath (Join-Path $AppDir 'local-llm.json')) {
        Write-Warning 'The local LLM set-up (Windows firewall rules, OLLAMA_HOST, Ollama and its models) is separate and still in place. To undo it:  powershell -ExecutionPolicy Bypass -File .\windows\Setup-LocalLLM.ps1 -Remove'
    }
}

# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

# -LocalLLM: the guide is a script of its own (it can also be run later). Its
# outcome never turns a finished installation into a failed one.
function Invoke-LocalLlmGuide {
    $guide = Join-Path $PSScriptRoot 'Setup-LocalLLM.ps1'
    if (-not (Test-Path -LiteralPath $guide)) {
        Write-Warning "-LocalLLM: $guide is missing; the local LLM guide was not started."
        return
    }
    Write-Step 'Local LLM guide (-LocalLLM)'
    & (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe') -NoProfile -ExecutionPolicy Bypass -File $guide
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "The local LLM guide did not finish (see above). Cybertron itself is installed. Run the guide again any time:  powershell -ExecutionPolicy Bypass -File `"$guide`""
    }
}

function Invoke-Main {
    if ($RemoveDistro -and -not $Uninstall) { Stop-Install '-RemoveDistro only works together with -Uninstall.' }
    if ($LocalLLM -and $Uninstall) { Stop-Install '-LocalLLM cannot be combined with -Uninstall. To undo the local LLM set-up run Setup-LocalLLM.ps1 -Remove.' }
    $saved = Read-SavedSettings $ConfigPath
    if ($Uninstall) {
        Invoke-Uninstall $saved
        return
    }

    if (-not (Test-Path -LiteralPath (Join-Path $RepoRoot 'vm\provision.sh'))) {
        Stop-Install "This script must stay inside the Cybertron folder (expected $RepoRoot\vm\provision.sh)."
    }
    $settings = Resolve-InstallSettings $BoundParameters $saved
    # Fail on contradicting options before anything is installed.
    [void](Get-AutostartAction $BoundParameters $false)

    Write-Host 'CYBERTRON installer' -ForegroundColor Cyan
    Write-Note "Source: $RepoRoot"
    Write-Note "Mode:   $($settings.mode)"
    if ($settings.mode -eq 'wsl') { Write-Note "Distro: $($settings.distro)" } else { Write-Note "VM:     $($settings.sshHost)" }
    if ($settings.inherited.Count -gt 0) {
        Write-Note ("Using saved settings from the previous run: " + ($settings.inherited -join ', '))
    }
    foreach ($warning in $settings.warnings) { Write-Warning $warning }
    if ($AllowFrom -ne '') {
        [void](Get-AllowFromOption $AllowFrom)      # fail on a bad value before anything is installed
        if ($settings.mode -eq 'wsl') {
            Write-Warning '-AllowFrom is ignored in WSL mode: Cybertron only listens on 127.0.0.1 inside the distribution, so only this PC can reach it.'
        }
    }

    if ($settings.mode -eq 'wsl') {
        # Use GPU is off while files change. When it was on, the next start turns it on again.
        if ((Invoke-GpuScript @('-Mode', 'end', '-KeepJobs')) -ne 0) { Write-Warning 'Use GPU could not be ended before the upgrade. Restart Windows if it does not work afterwards.' }
        $result = Install-ViaWsl $settings
    }
    else {
        $result = Install-ViaSsh $settings
    }
    Install-WindowsSide $result
    if ($result.mode -eq 'wsl') {
        # Optional: a problem here never turns a finished installation into a failed one.
        try { Install-GpuFiles } catch { Write-Warning ('The GPU part was not installed: ' + $_.Exception.Message) }
    }

    $url = 'http://' + $result.address + ':' + $result.port + '/'
    Write-Host ''
    Write-Host '==============================================================' -ForegroundColor Cyan
    Write-Host ' CYBERTRON is installed' -ForegroundColor Cyan
    Write-Host '==============================================================' -ForegroundColor Cyan
    Write-Host "  Open:         the 'Cybertron' shortcut on your Desktop, or $url"
    Write-Host '  Login:        none. The window opens straight into the grid; there is no'
    Write-Host '                password and no setup token.'
    Write-Host '                (Only if you switched the password login on yourself, "Login:" in the'
    Write-Host '                provisioning output above says so and the window asks for it.)'
    if ($result.mode -eq 'wsl') {
        Write-Host '  Reachable:    from this PC only (127.0.0.1 inside WSL, through localhost forwarding).'
    }
    else {
        Write-Host '  Reachable:    see "UI reachable from" in the provisioning output above.'
        Write-Host '                Anything that can connect from there controls the programs.'
        Write-Host '                Change it with:  Install-Cybertron.ps1 -AllowFrom <auto | ip,ip/cidr>'
    }
    Write-Host ''

    if (-not $NoLaunch) {
        $launcher = Join-Path $AppDir 'Start-Cybertron.ps1'
        & (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe') -NoProfile -ExecutionPolicy Bypass -File $launcher
    }
    if ($LocalLLM) { Invoke-LocalLlmGuide }
}

# Dot-sourcing (". .\Install-Cybertron.ps1") only loads the functions (tests).
if ($MyInvocation.InvocationName -eq '.') { return }

$exitCode = 0
$previousEncoding = $null
try {
    # Linux commands answer in UTF-8; Windows PowerShell would decode their
    # output with the OEM code page otherwise. There may be no console at all.
    try {
        $previousEncoding = [Console]::OutputEncoding
        [Console]::OutputEncoding = New-Object Text.UTF8Encoding($false)
    }
    catch { $previousEncoding = $null }
    Invoke-Main
}
catch {
    Write-Host ''
    if ($Uninstall) { Write-Host 'CYBERTRON UNINSTALL FAILED' -ForegroundColor Red }
    else { Write-Host 'CYBERTRON INSTALL FAILED' -ForegroundColor Red }
    Write-Host $_.Exception.Message -ForegroundColor Red
    Write-Host ''
    $exitCode = 1
}
finally {
    if ($null -ne $previousEncoding) {
        try { [Console]::OutputEncoding = $previousEncoding } catch { }
    }
}
exit $exitCode
