<#
.SYNOPSIS
    Runs the install / update / uninstall flow of Install-Cybertron.ps1 (WSL and
    ssh mode) against a simulated wsl.exe / ssh.exe. Needs no WSL, installs
    nothing and only writes below %TEMP%:

        powershell -NoProfile -ExecutionPolicy Bypass -File .\windows\tests\Test-InstallFlow.ps1

    Exit code 0 = all checks passed.
#>
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$windowsDir = Split-Path -Parent $here
$sandbox = Join-Path $env:TEMP ('cybertron-flow-' + [Guid]::NewGuid().ToString('N'))
[void](New-Item -ItemType Directory -Path (Join-Path $sandbox 'tmp') -Force)
$realLocalAppData = $env:LOCALAPPDATA
$realTemp = $env:TEMP
$env:LOCALAPPDATA = Join-Path $sandbox 'appdata'
$env:TEMP = Join-Path $sandbox 'tmp'
$script:Failures = 0
$script:Checks = 0

function Check([string]$Name, $Actual, $Expected) {
    $script:Checks++
    $a = ($Actual | ConvertTo-Json -Compress -Depth 4)
    $e = ($Expected | ConvertTo-Json -Compress -Depth 4)
    if ($a -ne $e) {
        $script:Failures++
        Write-Host "FAIL  $Name`n      expected $e`n      actual   $a" -ForegroundColor Red
    }
}

. (Join-Path $windowsDir 'Install-Cybertron.ps1')

# A stand-in repository, so the test does not depend on the real vm/provision.sh.
$RepoRoot = Join-Path $sandbox 'repo'
[void](New-Item -ItemType Directory -Path (Join-Path $RepoRoot 'vm') -Force)
Set-Content -LiteralPath (Join-Path $RepoRoot 'vm\provision.sh') -Encoding ASCII -Value "#!/bin/bash`n# options: --port N --with-node --wsl-keep-windows-drives --uninstall`n"

# ---- the simulated WSL ------------------------------------------------------
$W = $null
function Reset-World($Version) {
    $script:W = @{
        version = $Version      # $null = WSL missing
        distros = @{}           # name -> @{ files = @{}; systemd = $false; pendingSystemd = $false; wslVersion = '2'; drvfs = $true; interop = $true; lockConfigured = $false; port = '7717' }
        running = @()
        log     = New-Object System.Collections.ArrayList
        provisionRuns = New-Object System.Collections.ArrayList
        provisionLocksDown = $true      # provision.sh writes [automount]/[interop] enabled=false
        provisionAppliesNow = $false    # ... and applies it without a restart
        systemdBroken = $false
        provisionFailCode = 0           # not 0: provision.sh fails with this code before it changes anything
        sshRuns = New-Object System.Collections.ArrayList     # remote command lines given to ssh.exe
        sshFailCode = 0                 # not 0: ssh.exe cannot reach the VM and ends with this code
        gitFiles = $null                # what git lists, when the repository is a git checkout
        packed = New-Object System.Collections.ArrayList      # then: the files that each tar run found
    }
    # (test folders below the sandbox, never a real installation)
    Remove-Item -LiteralPath (Join-Path $env:LOCALAPPDATA 'Cybertron') -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath (Join-Path $sandbox 'shell') -Recurse -Force -ErrorAction SilentlyContinue
}
function New-FakeDistro([string]$Name) {
    $W.distros[$Name] = @{ files = @{}; systemd = $false; pendingSystemd = $false; wslVersion = '2'; drvfs = $true; interop = $true; lockConfigured = $false; port = '7717' }
    return $W.distros[$Name]
}
function Test-Shortcut([string]$Key) {
    $paths = Get-ShortcutPaths
    return (Test-Path -LiteralPath $paths[$Key])
}
function Find-Distro([string]$Name) {
    foreach ($key in @($W.distros.Keys)) { if ($key -ieq $Name) { return $W.distros[$key] } }
    return $null
}
function Invoke-FakeLinux($D, [string[]]$Command) {
    $c = $Command -join ' '
    switch -Regex ($c) {
        '^true$' { return @{ code = 0; out = @() } }
        '^test -[edxf] (\S+)$' { if ($D.files.ContainsKey($Matches[1])) { return @{ code = 0; out = @() } } else { return @{ code = 1; out = @() } } }
        '^touch (\S+)$' { $D.files[$Matches[1]] = 1; return @{ code = 0; out = @() } }
        '^mkdir -m 700 (\S+)$' { $D.files[$Matches[1]] = 1; return @{ code = 0; out = @() } }
        '^rm -rf (.+)$' { foreach ($p in $Matches[1].Split(' ')) { $D.files.Remove($p) }; return @{ code = 0; out = @() } }
        '^grep -qiE \S+ /etc/wsl\.conf$' { if ($D.lockConfigured) { return @{ code = 0; out = @() } } else { return @{ code = 1; out = @() } } }
        '^/opt/cybertron/vm/gridctl wsl-lockdown$' { return @{ code = 0; out = @() } }
        '^grep -q drvfs /proc/mounts$' { if ($D.drvfs) { return @{ code = 0; out = @() } } else { return @{ code = 1; out = @() } } }
        '^grep -qsx enabled /proc/sys/fs/binfmt_misc/WSLInterop' { if ($D.interop) { return @{ code = 0; out = @() } } else { return @{ code = 1; out = @() } } }
        '^grep -qs -e --uninstall (\S+)$' { if ($D.files.ContainsKey($Matches[1])) { return @{ code = 0; out = @() } } else { return @{ code = 1; out = @() } } }
        '^sed -n s/\^CYBERTRON_PORT=//p /etc/cybertron/cybertron\.env$' {
            if ($D.files.ContainsKey('/etc/cybertron')) { return @{ code = 0; out = @($D.port) } }
            return @{ code = 2; out = @('sed: cannot read /etc/cybertron/cybertron.env: No such file or directory') }
        }
        '^bash /opt/cybertron-bootstrap\.sh staged /opt/cybertron-src ?(.*)$' {
            $extra = $Matches[1]
            [void]$W.provisionRuns.Add($extra)
            if (-not $D.files.ContainsKey('/opt/cybertron-src') -or -not $D.files.ContainsKey('/opt/cybertron-bootstrap.sh')) { return @{ code = 127; out = @() } }
            if (-not $D.systemd) { $D.pendingSystemd = $true; return @{ code = 3; out = @() } }
            if ($W.provisionFailCode -ne 0) { return @{ code = $W.provisionFailCode; out = @() } }
            $D.files['/etc/cybertron'] = 1
            $D.files['/etc/cybertron/layout'] = 1
            if ($extra -match '--port (\d+)') { $D.port = $Matches[1] }
            if ($W.provisionLocksDown -and $extra -notmatch '--wsl-keep-windows-drives') {
                $D.lockConfigured = $true
                if ($W.provisionAppliesNow) { $D.drvfs = $false; $D.interop = $false }
            }
            return @{ code = 0; out = @() }
        }
        '^bash /opt/cybertron/vm/provision\.sh --uninstall$' {
            foreach ($old in @('/etc/cybertron', '/etc/cybertron/layout')) { $D.files.Remove($old) }
            return @{ code = 0; out = @() }
        }
    }
    throw "simulated Linux: unexpected command: $c"
}
function Invoke-FakeWsl([string[]]$A) {
    [void]$W.log.Add(($A -join ' '))
    $c = $A -join ' '
    if ($null -eq $W.version) { return @{ code = 1; out = @('The Windows Subsystem for Linux is not installed.') } }
    if ($c -eq '--version') { return @{ code = 0; out = @("WSL version: $($W.version).0", 'Kernel version: 6.6.87.2-1') } }
    if ($c -eq '-l -q') { return @{ code = 0; out = @($W.distros.Keys) } }
    if ($c -eq '-l --running -q') { return @{ code = 0; out = @($W.running) } }
    if ($c -eq '-l -v') {
        $out = @('  NAME      STATE     VERSION')
        foreach ($key in $W.distros.Keys) { $out += ('  ' + $key + '    Stopped    ' + $W.distros[$key].wslVersion) }
        return @{ code = 0; out = $out }
    }
    if ($c -match '^--install -d Ubuntu-24\.04 --name (\S+) --no-launch$') {
        if ([Version]$W.version -lt [Version]'2.4.4') { return @{ code = 1; out = @('Invalid command line argument: --name') } }
        [void](New-FakeDistro $Matches[1]); return @{ code = 0; out = @() }
    }
    if ($c -match '^--install -d (\S+) --no-launch$') { [void](New-FakeDistro $Matches[1]); return @{ code = 0; out = @() } }
    if ($c -match '^--export (\S+) ') { if ($null -eq (Find-Distro $Matches[1])) { return @{ code = 1; out = @() } }; return @{ code = 0; out = @() } }
    if ($c -match '^--import (\S+) .* --version 2$') { [void](New-FakeDistro $Matches[1]); return @{ code = 0; out = @() } }
    if ($c -match '^--unregister (\S+)$') { $W.distros.Remove($Matches[1]); return @{ code = 0; out = @() } }
    if ($c -match '^--set-version (\S+) 2$') { (Find-Distro $Matches[1]).wslVersion = '2'; return @{ code = 0; out = @() } }
    if ($c -match '^--terminate (\S+)$') {
        $d = Find-Distro $Matches[1]
        if ($null -ne $d) {
            if ($d.pendingSystemd -and -not $W.systemdBroken) { $d.systemd = $true; $d.files['/run/systemd/system'] = 1 }
            if ($d.lockConfigured) { $d.drvfs = $false; $d.interop = $false }
        }
        return @{ code = 0; out = @() }
    }
    if ($c -eq '--shutdown') { return @{ code = 0; out = @() } }
    if ($c -match '^-d (\S+) -u root --exec (.+)$') {
        $d = Find-Distro $Matches[1]
        if ($null -eq $d) { return @{ code = 1; out = @('There is no distribution with the supplied name.') } }
        $skip = 5
        return (Invoke-FakeLinux $d @($A | Select-Object -Skip $skip))
    }
    throw "simulated wsl.exe: unexpected arguments: $c"
}
function wsl.exe {
    $r = Invoke-FakeWsl ([string[]]$args)
    $global:LASTEXITCODE = $r.code
    foreach ($line in $r.out) { $line }
}
function Invoke-Streamed([string]$Exe, [string[]]$Arguments) {
    if ($Exe -eq 'scp.exe') { [void]$W.log.Add('scp.exe ' + ($Arguments -join ' ')); return 0 }
    if ($Exe -eq 'ssh.exe') {
        [void]$W.log.Add('ssh.exe ' + ($Arguments -join ' '))
        if ($W.sshFailCode -ne 0) { return $W.sshFailCode }
        $remote = $Arguments[$Arguments.Count - 1]
        [void]$W.sshRuns.Add($remote)
        # provision.sh in the VM (it refuses an installation it does not recognise with exit 1)
        if ($remote -like 'sudo bash ./cybertron-bootstrap.sh *' -and $W.provisionFailCode -ne 0) { return $W.provisionFailCode }
        return 0
    }
    if ($Exe -ne 'wsl.exe') { throw "unexpected program: $Exe" }
    return (Invoke-FakeWsl $Arguments).code
}
# Found by the installer's "is the OpenSSH client there?" check; never run
# (Invoke-Streamed above stands in for them).
function ssh.exe { throw 'ssh.exe must not be run directly' }
function scp.exe { throw 'scp.exe must not be run directly' }
# Asked for the commit, which stays unknown; the list of files is in Invoke-CmdLine.
function git.exe { $global:LASTEXITCODE = 128 }
# Shortcuts land below the sandbox, as plain files.
function Get-ShortcutPath([string]$Folder, [string]$Name) {
    $directory = Join-Path (Join-Path $sandbox 'shell') $Folder
    if (-not (Test-Path -LiteralPath $directory)) { [void](New-Item -ItemType Directory -Path $directory -Force) }
    return (Join-Path $directory $Name)
}
function New-GridShortcut([string]$Path, [string]$Arguments, [string]$Description) {
    Set-Content -LiteralPath $Path -Value $Arguments -Encoding ASCII
}
function Invoke-CmdLine([string]$CommandLine, [string]$WorkingDirectory) {
    [void]$W.log.Add('CMD ' + $CommandLine)
    if ($CommandLine -match '^tar\.exe -c(z)?f - .* \. > "%CYBERTRON_TAR%"$') {
        if ($null -ne $W.gitFiles) {
            $names = @(Get-ChildItem -LiteralPath $WorkingDirectory -Recurse -Force | Where-Object { -not $_.PSIsContainer } | ForEach-Object { $_.Name } | Sort-Object)
            [void]$W.packed.Add($names -join ' ')
            return 0
        }
        if ($WorkingDirectory -ne $RepoRoot) { throw 'tar must run inside the repository' }
        return 0
    }
    if ($CommandLine -match '^git\.exe .* ls-files -z .* > "%CYBERTRON_LIST%"$') {
        if ($WorkingDirectory -ne $RepoRoot) { throw 'git must run inside the repository' }
        [IO.File]::WriteAllText($env:CYBERTRON_LIST, (($W.gitFiles + '') -join [string][char]0))
        return 0
    }
    if ($CommandLine -match '^wsl\.exe -d (\S+) -u root --exec tar -xf - -C /opt/cybertron-src --no-same-owner --no-same-permissions < "%CYBERTRON_TAR%"$') {
        if (-not (Find-Distro $Matches[1]).files.ContainsKey('/opt/cybertron-src')) { return 2 }
        return 0
    }
    if ($CommandLine -match '^wsl\.exe -d (\S+) -u root --exec dd of=/opt/cybertron-bootstrap\.sh status=none < "%CYBERTRON_BOOT%"$') {
        if (-not (Test-Path -LiteralPath $env:CYBERTRON_BOOT)) { throw 'bootstrap file missing' }
        (Find-Distro $Matches[1]).files['/opt/cybertron-bootstrap.sh'] = 1
        return 0
    }
    throw "unexpected cmd line: $CommandLine"
}
function Test-IsAdmin { return $false }
function Start-Sleep { }

# Runs the installer's main function like the command line would.
function Invoke-Installer($Bound) {
    $script:BoundParameters = $Bound
    $script:Force = [bool]($Bound.ContainsKey('Force') -and $Bound['Force'])
    $script:Uninstall = [bool]($Bound.ContainsKey('Uninstall') -and $Bound['Uninstall'])
    $script:RemoveDistro = [bool]($Bound.ContainsKey('RemoveDistro') -and $Bound['RemoveDistro'])
    $script:NoShortcuts = [bool]($Bound.ContainsKey('NoShortcuts') -and $Bound['NoShortcuts'])
    $script:AllowDowngrade = [bool]($Bound.ContainsKey('AllowDowngrade') -and $Bound['AllowDowngrade'])
    $script:NoLaunch = $true
    $W.log.Clear()
    $W.provisionRuns.Clear()
    $W.sshRuns.Clear()
    try {
        [void](Invoke-Main 6>$null 3>$null)
        return ''
    }
    catch {
        return $_.Exception.Message
    }
}
function Read-Config { return ((Get-Content -LiteralPath $ConfigPath -Raw) | ConvertFrom-Json) }
function Log-Has([string]$Pattern) { return (@($W.log | Where-Object { $_ -match $Pattern }).Count -gt 0) }

try {
    # 1. fresh PC with current WSL: dedicated distro via --name, systemd restart, lock-down restart
    Reset-World '2.5.9'
    [void](New-FakeDistro 'Ubuntu-24.04')          # the user's own distribution
    $W.distros['Ubuntu-24.04'].files['/home/me/work'] = 1
    $err = Invoke-Installer @{}
    Check '1 no error' $err ''
    Check '1 dedicated distro created' ($null -ne (Find-Distro 'Cybertron')) $true
    Check '1 used --name' (Log-Has '^--install -d Ubuntu-24\.04 --name Cybertron --no-launch$') $true
    Check '1 personal distro never addressed' (Log-Has '(-d|--terminate|--unregister|--export|--set-version) Ubuntu-24\.04( |$)(?!--name)') $false
    Check '1 personal distro untouched' @($W.distros['Ubuntu-24.04'].files.Keys) @('/home/me/work')
    Check '1 no wslpath, no /mnt' (Log-Has 'wslpath|/mnt/') $false
    Check '1 no --shutdown needed' (Log-Has '^--shutdown$') $false
    Check '1 provision ran twice (systemd restart) without --port' @($W.provisionRuns) @('', '')
    Check '1 marker written' (Find-Distro 'Cybertron').files.ContainsKey('/etc/.cybertron-dedicated') $true
    Check '1 staging cleaned up' ((Find-Distro 'Cybertron').files.ContainsKey('/opt/cybertron-src') -or (Find-Distro 'Cybertron').files.ContainsKey('/opt/cybertron-bootstrap.sh')) $false
    Check '1 lock-down in effect' @((Find-Distro 'Cybertron').drvfs, (Find-Distro 'Cybertron').interop) @($false, $false)
    $c = Read-Config
    Check '1 config' @($c.mode, $c.distro, $c.port, $c.createdDistro, $c.keepWindowsDrives) @('wsl', 'Cybertron', 7717, $true, $false)
    Check '1 launcher copied' (Test-Path -LiteralPath (Join-Path $AppDir 'Start-Cybertron.ps1')) $true
    Check '1 temp files removed' @(Get-ChildItem -LiteralPath $env:TEMP -Force).Count 0
    Check '1 layout record written by provision.sh' (Find-Distro 'Cybertron').files.ContainsKey('/etc/cybertron/layout') $true
    Check '1 shortcuts, no autostart' @((Test-Shortcut 'desktop'), (Test-Shortcut 'programs'), (Test-Shortcut 'startup')) @($true, $true, $false)

    # 2. plain re-run = update of the same distro, nothing recreated, port untouched
    (Find-Distro 'Cybertron').port = '7800'     # changed inside the VM meanwhile
    $err = Invoke-Installer @{}
    Check '2 no error' $err ''
    Check '2 nothing installed' (Log-Has '^--install|^--import|^--unregister') $false
    Check '2 provision once, no --port' @($W.provisionRuns) @('')
    Check '2 no restart needed' (Log-Has '^--terminate') $false
    Check '2 config follows the real port' (Read-Config).port 7800

    # 3. explicit port is passed on and saved
    $err = Invoke-Installer @{ Port = 7900 }
    Check '3 no error' $err ''
    Check '3 --port passed' @($W.provisionRuns) @('--port 7900')
    Check '3 config port' (Read-Config).port 7900
    $err = Invoke-Installer @{}
    Check '3b later plain re-run keeps 7900 without forcing it' @(@($W.provisionRuns), (Read-Config).port) @(@(''), 7900)

    # 4. existing personal distro: refused without -Force, nothing changed
    Reset-World '2.5.9'
    $mine = New-FakeDistro 'Ubuntu-24.04'
    $mine.wslVersion = '1'
    $err = Invoke-Installer @{ Distro = 'Ubuntu-24.04' }
    Check '4 refused' ($err -like "*already exists and was not created by Cybertron*-Distro Ubuntu-24.04 -Force*") $true
    Check '4 not converted, not provisioned, not restarted' (Log-Has '--set-version|bash|--terminate|--shutdown|touch|mkdir') $false
    Check '4 no config written' (Test-Path -LiteralPath $ConfigPath) $false
    $err = Invoke-Installer @{ Distro = 'Ubuntu-24.04'; Force = $true }
    Check '4b -Force installs' $err ''
    Check '4b converted to WSL 2' $mine.wslVersion '2'
    Check '4b not marked as dedicated' @($mine.files.ContainsKey('/etc/.cybertron-dedicated'), (Read-Config).createdDistro) @($false, $false)
    $err = Invoke-Installer @{}
    Check '4c update needs no -Force (distro from config, /etc/cybertron present)' $err ''
    $err = Invoke-Installer @{ Uninstall = $true; RemoveDistro = $true }
    Check '4d -RemoveDistro refuses a personal distro' ($err -like '*was not created by the Cybertron installer*') $true
    Check '4d still registered' ($null -ne (Find-Distro 'Ubuntu-24.04')) $true
    Check '4d windows side kept' (Test-Path -LiteralPath $ConfigPath) $true
    $err = Invoke-Installer @{ Uninstall = $true }
    Check '4e uninstall without Linux uninstaller stops' ($err -like '*has no uninstaller*add -Force*') $true
    Check '4e windows side kept' (Test-Path -LiteralPath $ConfigPath) $true
    $mine.files['/opt/cybertron/vm/provision.sh'] = 1
    $err = Invoke-Installer @{ Uninstall = $true }
    Check '4f uninstall' $err ''
    Check '4f Linux side removed, distro kept and not terminated' @($mine.files.ContainsKey('/etc/cybertron'), ($null -ne (Find-Distro 'Ubuntu-24.04')), (Log-Has '^--terminate|^--unregister')) @($false, $true, $false)
    Check '4f windows side removed' (Test-Path -LiteralPath $AppDir) $false

    # 5. old WSL (no --name)
    Reset-World '2.3.26'
    [void](New-FakeDistro 'Ubuntu-24.04')
    $err = Invoke-Installer @{}
    Check '5 refuses to go through an existing Ubuntu-24.04' ($err -like '*already exists on this PC and will not be touched*wsl --update*') $true
    Check '5 nothing touched' (Log-Has '--export|--import|--unregister|--install|-d Ubuntu-24\.04 ') $false
    Reset-World '2.3.26'
    $err = Invoke-Installer @{}
    Check '5b export/import route' $err ''
    Check '5b order' @($W.log | Where-Object { $_ -match '^--(install|export|import|unregister)' } | ForEach-Object { $_.Split(' ')[0] }) @('--install', '--export', '--import', '--unregister')
    Check '5b only Cybertron remains' @($W.distros.Keys) @('Cybertron')
    Check '5b imported below the app folder' (Log-Has ('^--import Cybertron ' + [regex]::Escape((Join-Path $AppDir 'distro')) + ' ')) $true
    Check '5b created' (Read-Config).createdDistro $true

    # 6. failed provisioning is remembered: plain re-run continues with the same custom target
    Reset-World '2.5.9'
    $W.provisionLocksDown = $false
    $err = Invoke-Installer @{ Distro = 'Grid2'; Port = 7800; WithNode = $true; KeepWindowsDrives = $true }
    Check '6 ok' $err ''
    Check '6 args' $W.provisionRuns[1] '--port 7800 --with-node --wsl-keep-windows-drives'
    Check '6 drives kept on request' (Find-Distro 'Grid2').drvfs $true
    $err = Invoke-Installer @{}
    Check '6b re-run' @($err, @($W.distros.Keys), @($W.provisionRuns)) @('', @('Grid2'), @('--with-node --wsl-keep-windows-drives'))
    $c = Read-Config
    Check '6b config' @($c.distro, $c.port, $c.withNode, $c.keepWindowsDrives) @('Grid2', 7800, $true, $true)
    $err = Invoke-Installer @{ KeepWindowsDrives = $false }
    Check '6c opt-out can be withdrawn' @($err, @($W.provisionRuns), (Read-Config).keepWindowsDrives) @('', @('--with-node'), $false)

    # 7. WSL missing, not administrator: instructions, nothing run
    Reset-World $null
    $err = Invoke-Installer @{}
    Check '7 instructions' ($err -like '*WSL is not installed*wsl --install --no-distribution*') $true
    Check '7 nothing installed' (Log-Has '--install') $false

    # 8. dedicated distro: uninstall + remove
    Reset-World '2.5.9'
    $W.provisionAppliesNow = $true
    $err = Invoke-Installer @{}
    Check '8 install' $err ''
    Check '8 lock-down applied by provision.sh: no extra restart' @($W.log | Where-Object { $_ -match '^--terminate' }).Count 1
    Remove-Item -LiteralPath $ConfigPath -Force      # even with the settings lost ...
    $err = Invoke-Installer @{}
    Check '8b re-run without config finds its own distro' @($err, @($W.distros.Keys), (Read-Config).createdDistro) @('', @('Cybertron'), $true)
    $err = Invoke-Installer @{ Uninstall = $true; RemoveDistro = $true }
    Check '8c removed' @($err, $W.distros.Count, (Test-Path -LiteralPath $AppDir)) @('', 0, $false)

    # 9. systemd never comes up while other distributions run: no silent wsl --shutdown
    Reset-World '2.5.9'
    [void](New-FakeDistro 'Work')
    $W.running = @('Work', 'Cybertron')
    $W.systemdBroken = $true
    $err = Invoke-Installer @{}
    Check '9 asks instead of shutting everything down' ($err -like '*other distributions are running: Work*wsl --shutdown*') $true
    Check '9 no shutdown' (Log-Has '^--shutdown$') $false
    $W.running = @('Cybertron')
    $err = Invoke-Installer @{}
    Check '9b alone: shutdown is used' (Log-Has '^--shutdown$') $true

    # ---- an installation this build does not recognise -------------------------
    # provision.sh refuses it (exit 1) before it changes anything; the installer
    # stops, points at provision.sh's own message and removes nothing.

    # 10. WSL: the distribution holds Cybertron data without a layout record
    Reset-World '2.5.9'
    $foreign = New-FakeDistro 'Cybertron'
    $foreign.systemd = $true
    foreach ($path in @('/run/systemd/system', '/etc/.cybertron-dedicated', '/etc/cybertron', '/opt/cybertron/vm/provision.sh')) { $foreign.files[$path] = 1 }
    $W.provisionFailCode = 1
    $err = Invoke-Installer @{}
    Check '10 stops with provision.sh output above' ($err -like '*Provisioning failed (exit code 1)*error is in the output above*') $true
    Check '10 provisioned once, nothing restarted or removed' @(@($W.provisionRuns).Count, (Log-Has '^--terminate|^--unregister|^--shutdown')) @(1, $false)
    Check '10 the grid is still there' @($foreign.files.ContainsKey('/etc/cybertron'), $foreign.files.ContainsKey('/etc/cybertron/layout')) @($true, $false)
    Check '10 no shortcuts created' (Test-Shortcut 'desktop') $false
    $W.provisionFailCode = 0
    $err = Invoke-Installer @{ Uninstall = $true }
    Check '10b uninstall still works' @($err, $foreign.files.ContainsKey('/etc/cybertron')) @('', $false)

    # 11. ssh mode: a plain installation, then a VM provision.sh does not recognise
    Reset-World '2.5.9'
    $err = Invoke-Installer @{ Mode = 'ssh'; SshHost = 'grid@10.0.0.5' }
    Check '11 ssh install' $err ''
    Check '11 provisioned over ssh' (@($W.sshRuns | Where-Object { $_ -like 'sudo bash ./cybertron-bootstrap.sh *' }).Count) 1
    Check '11 config' @((Read-Config).mode, (Read-Config).sshHost) @('ssh', 'grid@10.0.0.5')
    $W.provisionFailCode = 1
    $err = Invoke-Installer @{}
    Check '11b unrecognised installation in the VM: stops with provision.sh output above' ($err -like '*Provisioning failed (exit code 1)*error is in the output above*') $true
    Check '11b settings kept' (Read-Config).sshHost 'grid@10.0.0.5'

    # 12. version options: none for a provision.sh that does not know them (all
    # runs above), the launcher for one that does, the downgrade only on request
    Set-Content -LiteralPath (Join-Path $RepoRoot 'vm\provision.sh') -Encoding ASCII -Value "#!/bin/bash`n --port) ;;`n --source-commit) ;;`n --launcher) ;;`n --allow-downgrade) ;;`n"
    [void](New-Item -ItemType Directory -Path (Join-Path $RepoRoot 'server\cybertron') -Force)
    Set-Content -LiteralPath (Join-Path $RepoRoot 'server\cybertron\__init__.py') -Encoding ASCII -Value '__version__ = "0.4.2"'
    Reset-World '2.5.9'
    $err = Invoke-Installer @{}
    Check '12 wsl: launcher passed, also after the systemd restart' @($err, @($W.provisionRuns)) @('', @('--launcher windows:0.4.2', '--launcher windows:0.4.2'))
    $err = Invoke-Installer @{ AllowDowngrade = $true }
    Check '12b wsl: downgrade on request' @($err, @($W.provisionRuns)) @('', @('--launcher windows:0.4.2 --allow-downgrade'))
    $err = Invoke-Installer @{}
    Check '12c the request is not remembered' @($err, @($W.provisionRuns)) @('', @('--launcher windows:0.4.2'))
    $W.provisionFailCode = 1                       # provision.sh refuses the older folder
    $err = Invoke-Installer @{}
    Check '12d refused: stops with provision.sh output above, asked once' @(($err -like '*Provisioning failed (exit code 1)*error is in the output above*'), @($W.provisionRuns).Count) @($true, 1)
    Reset-World '2.5.9'
    $err = Invoke-Installer @{ Mode = 'ssh'; SshHost = 'grid@10.0.0.5'; AllowDowngrade = $true }
    Check '12e ssh: same options on the remote command line' @($err, (@($W.sshRuns | Where-Object { $_ -like '* --launcher windows:0.4.2 --allow-downgrade ; rc=*' }).Count)) @('', 1)

    # 13. the folder is a git checkout: what git does not list is not packed
    [void](New-Item -ItemType Directory -Path (Join-Path $RepoRoot '.git'))
    Set-Content -LiteralPath (Join-Path $RepoRoot 'private.txt') -Encoding ASCII -Value 'x'
    Reset-World '2.5.9'
    $W.gitFiles = @('gone.txt', 'server/cybertron/__init__.py', 'vm/provision.sh')
    $err = Invoke-Installer @{}
    Check '13 wsl: only what git lists is packed' @($err, @($W.packed | Select-Object -Unique)) @('', @('__init__.py provision.sh'))
    Reset-World '2.5.9'
    $W.gitFiles = @('server/cybertron/__init__.py', 'vm/provision.sh')
    $err = Invoke-Installer @{ Mode = 'ssh'; SshHost = 'grid@10.0.0.5' }
    Check '13b ssh: the same' @($err, @($W.packed)) @('', @('__init__.py provision.sh'))
}
finally {
    $env:LOCALAPPDATA = $realLocalAppData
    $env:TEMP = $realTemp
    Remove-Item -LiteralPath $sandbox -Recurse -Force -ErrorAction SilentlyContinue
}

Write-Host ''
if ($script:Failures -gt 0) {
    Write-Host "$($script:Failures) of $($script:Checks) checks FAILED" -ForegroundColor Red
    exit 1
}
Write-Host "All $($script:Checks) checks passed" -ForegroundColor Green
exit 0
