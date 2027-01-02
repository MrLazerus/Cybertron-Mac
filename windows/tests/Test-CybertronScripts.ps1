<#
.SYNOPSIS
    Self-test for the pure logic of Install-Cybertron.ps1, Start-Cybertron.ps1
    and Setup-LocalLLM.ps1.
    Needs no WSL and changes nothing outside %TEMP%:

        powershell -NoProfile -ExecutionPolicy Bypass -File .\windows\tests\Test-CybertronScripts.ps1

    Exit code 0 = all checks passed.
#>
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$windowsDir = Split-Path -Parent $here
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

function Check-Throws([string]$Name, [scriptblock]$Block, [string]$Like) {
    $script:Checks++
    $message = $null
    try { [void](& $Block) } catch { $message = $_.Exception.Message }
    if ($null -eq $message -or $message -notlike $Like) {
        $script:Failures++
        Write-Host "FAIL  $Name (expected an error like '$Like', got '$message')" -ForegroundColor Red
    }
}

# --- the scripts parse -------------------------------------------------------
foreach ($name in @('Install-Cybertron.ps1', 'Start-Cybertron.ps1', 'Cybertron-Gpu.ps1', 'Setup-LocalLLM.ps1')) {
    $tokens = $null
    $errors = $null
    [void][System.Management.Automation.Language.Parser]::ParseFile((Join-Path $windowsDir $name), [ref]$tokens, [ref]$errors)
    Check "$name parses" @($errors).Count 0
    foreach ($problem in @($errors)) { Write-Host ('      ' + $problem.ToString()) -ForegroundColor Red }
}

# --- installer ---------------------------------------------------------------
. (Join-Path $windowsDir 'Install-Cybertron.ps1')

Check 'dot-sourcing does not run the installer' (Test-Path Function:\Resolve-InstallSettings) $true

# wsl --version parsing (UTF-8, UTF-16 leftovers, localised labels, garbage)
Check 'version en' ([string](ConvertFrom-WslVersionText @('WSL version: 2.4.13.0', 'Kernel version: 5.15.167.4-1'))) '2.4.13'
Check 'version de' ([string](ConvertFrom-WslVersionText @('', 'WSL-Version: 2.3.26.0', 'Kernelversion: 5.15.167.4-1'))) '2.3.26'
Check 'version none' (ConvertFrom-WslVersionText @('Invalid command line option: --version', 'Copyright (c) Microsoft')) $null
Check 'name needs 2.4.4 (below)' (Test-WslSupportsName (New-Object Version(2, 4, 3))) $false
Check 'name needs 2.4.4 (equal)' (Test-WslSupportsName (New-Object Version(2, 4, 4))) $true
Check 'name needs 2.4.4 (2.10)' (Test-WslSupportsName (New-Object Version(2, 10, 0))) $true
Check 'name needs 2.4.4 (unknown)' (Test-WslSupportsName $null) $false

Check 'distro list' @(Select-DistroNames @('Ubuntu-24.04', ' Cybertron ', '', 'Windows Subsystem for Linux has no installed distributions.', 'docker-desktop')) @('Ubuntu-24.04', 'Cybertron', 'docker-desktop')

Check 'format plain' (Format-Argument 'abc') 'abc'
Check 'format space' (Format-Argument 'C:\Program Files\x') '"C:\Program Files\x"'
Check 'format trailing backslash' (Format-Argument 'C:\a b\') '"C:\a b\\"'
Check 'format empty' (Format-Argument '') '""'

# first install
$s = Resolve-InstallSettings @{} $null
Check 'fresh: mode' $s.mode 'wsl'
Check 'fresh: dedicated distro' $s.distro 'Cybertron'
Check 'fresh: port' $s.port 7717
Check 'fresh: port not forced' $s.portExplicit $false
Check 'fresh: no warnings' @($s.warnings).Count 0
Check 'fresh: provision args' @(Get-ProvisionArgs $s '--wsl-keep-windows-drives').Count 0

# plain re-run keeps everything (#54)
$saved = ConvertTo-SavedSettings (@{ mode = 'wsl'; distro = 'MyUbuntu'; sshHost = ''; address = 'localhost'; port = 7800; withNode = $true; createdDistro = $true } | ConvertTo-Json | ConvertFrom-Json)
$s = Resolve-InstallSettings @{} $saved
Check 'rerun: distro kept' $s.distro 'MyUbuntu'
Check 'rerun: port kept' $s.port 7800
Check 'rerun: port not passed to provision.sh' $s.portExplicit $false
Check 'rerun: withNode kept' $s.withNode $true
Check 'rerun: createdDistro kept' $s.createdDistro $true
Check 'rerun: same target' $s.sameTarget $true
Check 'rerun: provision args' @(Get-ProvisionArgs $s '') @('--with-node')
Check 'rerun: says what it inherited' (($s.inherited -join '|') -like '*MyUbuntu*7800*') $true

# legacy config written by the first version (no new keys)
$legacy = ConvertTo-SavedSettings ('{ "mode": "wsl", "distro": "Ubuntu-24.04", "sshHost": "", "address": "localhost", "port": 7717 }' | ConvertFrom-Json)
$s = Resolve-InstallSettings @{} $legacy
Check 'legacy: keeps Ubuntu-24.04' $s.distro 'Ubuntu-24.04'
Check 'legacy: not marked as created' $s.createdDistro $false

# explicit options win; another target inherits nothing and warns
$s = Resolve-InstallSettings @{ Port = 7900 } $saved
Check 'explicit port' @($s.port, $s.portExplicit, $s.distro) @(7900, $true, 'MyUbuntu')
Check 'explicit port args' @(Get-ProvisionArgs $s '') @('--port', '7900', '--with-node')
$s = Resolve-InstallSettings @{ Distro = 'Other' } $saved
Check 'other distro: port not inherited' $s.port 7717
Check 'other distro: withNode not inherited' $s.withNode $false
Check 'other distro: createdDistro not inherited' $s.createdDistro $false
Check 'other distro: warns' @($s.warnings).Count 1
$s = Resolve-InstallSettings @{ Distro = 'myubuntu' } $saved
Check 'distro names are case-insensitive' $s.sameTarget $true
$s = Resolve-InstallSettings @{ WithNode = $false } $saved
Check '-WithNode:$false wins' $s.withNode $false

# ssh
$savedSsh = ConvertTo-SavedSettings (@{ mode = 'ssh'; distro = ''; sshHost = 'grid@10.0.0.5'; sshPort = 2222; address = '10.0.0.5'; port = 7801 } | ConvertTo-Json | ConvertFrom-Json)
$s = Resolve-InstallSettings @{} $savedSsh
Check 'ssh rerun' @($s.mode, $s.sshHost, $s.sshPort, $s.port, $s.portExplicit) @('ssh', 'grid@10.0.0.5', 2222, 7801, $false)
Check 'ssh rerun: no keep-drives' $s.keepWindowsDrives $false
$s = Resolve-InstallSettings @{ SshHost = 'grid@10.0.0.9' } $saved
Check '-SshHost alone selects ssh mode' @($s.mode, $s.sshHost, $s.port, $s.sshPort) @('ssh', 'grid@10.0.0.9', 7717, 22)
Check '-SshHost on a wsl install warns' @($s.warnings).Count 1
$s = Resolve-InstallSettings @{ Mode = 'wsl' } $savedSsh
Check 'explicit -Mode wsl does not inherit from ssh' @($s.distro, $s.port, $s.sameTarget) @('Cybertron', 7717, $false)
$s = Resolve-InstallSettings @{ Distro = 'Cybertron' } $savedSsh
Check '-Distro alone selects wsl mode' $s.mode 'wsl'
Check-Throws 'ssh without host' { Resolve-InstallSettings @{ Mode = 'ssh' } $null } '*-SshHost must look like*'
Check-Throws 'ssh host injection' { Resolve-InstallSettings @{ SshHost = 'a@b;rm -rf /' } $null } '*-SshHost must look like*'
Check-Throws 'bad distro name' { Resolve-InstallSettings @{ Distro = 'My Ubuntu' } $null } '*Invalid distribution name*'

# keep-drives opt-out is only passed to a provision.sh that knows it
$s = Resolve-InstallSettings @{ KeepWindowsDrives = $true } $null
Check 'keep drives: passed' @(Get-ProvisionArgs $s 'x --wsl-keep-windows-drives) y') @('--wsl-keep-windows-drives')
Check 'keep drives: unknown option not passed' @(Get-ProvisionArgs $s 'old script').Count 0
$s = Resolve-InstallSettings @{ Mode = 'ssh'; SshHost = 'a@b'; KeepWindowsDrives = $true } $null
Check 'keep drives: wsl only' $s.keepWindowsDrives $false

# version options: only plain values, and only to a provision.sh that knows them
$sha = '0123456789abcdef0123456789abcdef01234567'
$knows = "        --source-commit) a ;;`n        --launcher) b ;;`n        --allow-downgrade) c ;;`n"
Check 'version args: commit and launcher' @(Get-VersionArgs $knows '0.2.0' $sha $false) @('--source-commit', $sha, '--launcher', 'windows:0.2.0')
Check 'version args: changed files' (@(Get-VersionArgs $knows '0.2.0' ($sha + '-dirty') $false)[1]) ($sha + '-dirty')
Check 'version args: no commit known' @(Get-VersionArgs $knows '0.2.0' '' $false) @('--launcher', 'windows:0.2.0')
Check 'version args: downgrade on request' @(Get-VersionArgs $knows '0.2.0' '' $true) @('--launcher', 'windows:0.2.0', '--allow-downgrade')
Check 'version args: odd values are not passed' @(Get-VersionArgs $knows '0.2;reboot' ($sha + ';reboot') $false).Count 0
Check 'version args: a line break is not passed' @(Get-VersionArgs $knows "0.2.0`n" ($sha + "`n") $false).Count 0
Check 'version args: older provision.sh' @(Get-VersionArgs '# --launcher --source-commit --allow-downgrade' '0.2.0' $sha $true 3>$null).Count 0
Check 'version args: older provision.sh, downgrade asked for' ((@(Get-VersionArgs '' '0.2.0' $sha $true 3>&1) -join ' ') -like '*before the downgrade check*') $true
Check 'version args: this provision.sh knows them' @(Get-VersionArgs ([string](Get-Content -LiteralPath (Join-Path $RepoRoot 'vm\provision.sh') -Raw)) '0.2.0' $sha $true).Count 5
Check 'repo version' ((Get-RepoVersion $RepoRoot) -match '^\d+\.\d+\.\d+$') $true
$checkout = Join-Path $env:TEMP ('cybertron test ' + [Guid]::NewGuid().ToString('N'))
[void](New-Item -ItemType Directory -Path $checkout)
try {
    # stands in for Git for Windows
    $script:GitCalls = 0
    $script:GitHead = @($sha)
    $script:GitStatus = @()
    $script:GitStatusCode = 0
    function git.exe {
        $script:GitCalls++
        if ($args -contains 'rev-parse') { $global:LASTEXITCODE = 0; return $script:GitHead }
        $global:LASTEXITCODE = $script:GitStatusCode
        return $script:GitStatus
    }
    Check 'repo version: no such file' (Get-RepoVersion $checkout) ''
    Check 'repo commit: no checkout, git not asked' @((Get-RepoCommit $checkout), $script:GitCalls) @('', 0)
    [void](New-Item -ItemType Directory -Path (Join-Path $checkout '.git'))
    Check 'repo commit: clean' (Get-RepoCommit $checkout) $sha
    $script:GitStatus = @('warning: unable to access a file')
    Check 'repo commit: a warning is no change' (Get-RepoCommit $checkout) $sha
    $script:GitStatus = @(' M vm/gridctl')
    Check 'repo commit: changed file' (Get-RepoCommit $checkout) ($sha + '-dirty')
    $script:GitStatus = @('?? new.py')
    Check 'repo commit: new file' (Get-RepoCommit $checkout) ($sha + '-dirty')
    $script:GitStatusCode = 128
    Check 'repo commit: state unknown' (Get-RepoCommit $checkout) ''
    $script:GitStatusCode = 0
    $script:GitHead = @('fatal: detected dubious ownership in repository')
    Check 'repo commit: git refuses' (Get-RepoCommit $checkout) ''
}
finally {
    Remove-Item Function:\git.exe -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $checkout -Recurse -Force -ErrorAction SilentlyContinue
}

# what is packed for the grid: nothing that git ignores (with the real git.exe, when there is one)
$stage = Join-Path $env:TEMP ('cybertron-p' + [char]0x00E9 + ' ' + [Guid]::NewGuid().ToString('N'))
$source = Join-Path $stage 'src'
[void](New-Item -ItemType Directory -Path (Join-Path $source 'vm'))
[void](New-Item -ItemType Directory -Path (Join-Path $source 'private'))
try {
    $newName = 'n' + [char]0x00E9 + 'w file.txt'
    [IO.File]::WriteAllText((Join-Path $source 'vm\provision.sh'), 'x')
    [IO.File]::WriteAllText((Join-Path $source 'gone.txt'), 'x')
    [IO.File]::WriteAllText((Join-Path $source $newName), 'x')
    [IO.File]::WriteAllText((Join-Path $source 'private\notes.txt'), 'x')
    [IO.File]::WriteAllText((Join-Path $source 'run.log'), 'x')
    [IO.File]::WriteAllText((Join-Path $source '.gitignore'), "*.log`n")
    Check 'pack: no checkout' ((Get-PackFolder $source $stage) -eq $source) $true
    $haveGit = [bool](Get-Command 'git.exe' -ErrorAction SilentlyContinue)
    if ($haveGit) {
        Check 'pack: git init' (Invoke-CmdLine 'git.exe init -q' $source) 0
        Check 'pack: git add' (Invoke-CmdLine 'git.exe add vm .gitignore gone.txt' $source) 0
        [void][IO.Directory]::CreateDirectory((Join-Path $source '.git\info'))
        [IO.File]::WriteAllText((Join-Path $source '.git\info\exclude'), "private/`n")
        Remove-Item -LiteralPath (Join-Path $source 'gone.txt')
        $packed = Get-PackFolder $source $stage
        Check 'pack: a copy' ($packed -eq (Join-Path $stage 'files')) $true
        foreach ($name in @('.gitignore', $newName, 'vm\provision.sh')) {
            Check "pack: $name is there" ([IO.File]::Exists((Join-Path $packed $name))) $true
        }
        # not run.log, private\notes.txt, gone.txt or anything of .git
        Check 'pack: what git ignores stays behind' @(Get-ChildItem -LiteralPath $packed -Recurse -Force | Where-Object { -not $_.PSIsContainer }).Count 3
    }
    else { Write-Host 'SKIP  pack: git.exe is not installed' -ForegroundColor Yellow }
    # a .git that git cannot read: everything, as for a downloaded ZIP, and a warning
    Remove-Item -LiteralPath (Join-Path $source '.git') -Recurse -Force -ErrorAction SilentlyContinue
    [IO.File]::WriteAllText((Join-Path $source '.git'), 'damaged')
    $answer = @(Get-PackFolder $source $stage 3>&1)
    Check 'pack: git refuses' @(($answer[-1] -eq $source), (($answer -join ' ') -like '*files that git ignores are copied*')) @($true, $true)
    Check 'pack: no variable left' (Test-Path Env:\CYBERTRON_LIST) $false
}
finally {
    Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
}

# who may reach the UI (it has no login): ssh mode tells provision.sh
Check 'allow-from: default is a hint only' (Get-AllowFromOption '') '--allow-from-default=${SSH_CLIENT%% *}'
Check 'allow-from: auto replaces with this PC' (Get-AllowFromOption 'auto') '--allow-from=${SSH_CLIENT%% *}'
Check 'allow-from: explicit list' (Get-AllowFromOption '192.168.1.20,10.0.0.0/24') '--allow-from=192.168.1.20,10.0.0.0/24'
Check 'allow-from: no double quotes on the remote command line' ((Get-AllowFromOption '') -notmatch '"') $true
Check-Throws 'allow-from: injection' { Get-AllowFromOption '1.2.3.4;reboot' } '*-AllowFrom must be*'
Check-Throws 'allow-from: names are refused' { Get-AllowFromOption 'my-pc.local' } '*-AllowFrom must be*'

# damaged / hostile config.json is ignored
Check 'saved: unknown mode' (ConvertTo-SavedSettings ('{ "mode": "x" }' | ConvertFrom-Json)) $null
Check 'saved: null' (ConvertTo-SavedSettings $null) $null
Check 'saved: bad distro' (ConvertTo-SavedSettings ('{ "mode": "wsl", "distro": "a b; calc" }' | ConvertFrom-Json)) $null
$odd = ConvertTo-SavedSettings ('{ "mode": "wsl", "distro": "D", "port": "99999", "sshPort": "x" }' | ConvertFrom-Json)
Check 'saved: bad ports fall back' @($odd.port, $odd.sshPort) @(0, 22)
Check 'saved: bad port -> default' (Resolve-InstallSettings @{} $odd).port 7717

$tempConfig = Join-Path $env:TEMP ('cybertron-test-' + [Guid]::NewGuid().ToString('N') + '.json')
try {
    Set-Content -LiteralPath $tempConfig -Value '{ not json' -Encoding ASCII
    Check 'read: damaged file' (Read-SavedSettings $tempConfig 3>$null) $null
    $roundTrip = @{ mode = 'wsl'; distro = 'Cybertron'; sshHost = ''; sshPort = 22; address = 'localhost'; port = 7717; withNode = $false; keepWindowsDrives = $true; createdDistro = $true }
    ((ConvertTo-ConfigObject $roundTrip) | ConvertTo-Json) | Set-Content -LiteralPath $tempConfig -Encoding ASCII
    $back = Read-SavedSettings $tempConfig
    Check 'read: round trip' @($back.mode, $back.distro, $back.port, $back.keepWindowsDrives, $back.createdDistro) @('wsl', 'Cybertron', 7717, $true, $true)
    Check 'read: missing file' (Read-SavedSettings ($tempConfig + '.missing')) $null
}
finally {
    Remove-Item -LiteralPath $tempConfig -Force -ErrorAction SilentlyContinue
}

# autostart: never removed just because -Autostart was not repeated (#54)
Check 'autostart: plain re-run keeps it' (Get-AutostartAction @{} $true) 'create'
Check 'autostart: plain run does not add it' (Get-AutostartAction @{} $false) 'none'
Check 'autostart: -Autostart' (Get-AutostartAction @{ Autostart = $true } $false) 'create'
Check 'autostart: -NoAutostart' (Get-AutostartAction @{ NoAutostart = $true } $true) 'remove'
Check-Throws 'autostart: both' { Get-AutostartAction @{ Autostart = $true; NoAutostart = $true } $false } '*not both*'

Check 'tar excludes' (Get-TarExcludeArguments) '--exclude .git --exclude .venv --exclude node_modules --exclude __pycache__ --exclude .pytest_cache --exclude *.pyc --exclude .env --exclude .env.* --exclude *.db --exclude *.db-wal --exclude *.db-shm --exclude *.log'
Check 'port number' @((ConvertTo-PortNumber ' 7800 ' 1), (ConvertTo-PortNumber '' 2), (ConvertTo-PortNumber '0' 3)) @(7800, 2, 3)

# binary-safe redirection through cmd.exe, with a path PowerShell 5.1 could not round-trip through the OEM code page
$stage = Join-Path $env:TEMP ('cybertron-t' + [char]0x00E9 + [char]0x0436 + '-' + [Guid]::NewGuid().ToString('N'))
[void](New-Item -ItemType Directory -Path $stage)
try {
    $source = Join-Path $stage 'src'
    [void](New-Item -ItemType Directory -Path (Join-Path $source 'vm'))
    [void](New-Item -ItemType Directory -Path (Join-Path $source '.git'))
    [void](New-Item -ItemType Directory -Path (Join-Path $source 'a\__pycache__'))
    $bytes = New-Object byte[] 4096
    for ($i = 0; $i -lt $bytes.Length; $i++) { $bytes[$i] = [byte]($i % 256) }
    [IO.File]::WriteAllBytes((Join-Path $source 'vm\blob.bin'), $bytes)
    [IO.File]::WriteAllText((Join-Path $source '.git\config'), 'x')
    [IO.File]::WriteAllText((Join-Path $source '.gitattributes'), 'x')
    [IO.File]::WriteAllText((Join-Path $source 'a\__pycache__\m.pyc'), 'x')
    [IO.File]::WriteAllText((Join-Path $source 'a\m.pyc'), 'x')
    [IO.File]::WriteAllText((Join-Path $source 'a\m.py'), 'x')
    $env:CYBERTRON_TAR = Join-Path $stage 'out.tar'
    $code = Invoke-CmdLine ('tar.exe -cf - ' + (Get-TarExcludeArguments) + ' . > "%CYBERTRON_TAR%"') $source
    Check 'tar via cmd: exit code' $code 0
    $out = Join-Path $stage 'out'
    [void](New-Item -ItemType Directory -Path $out)
    $env:CYBERTRON_OUT = $out
    # the same "< file" redirection that feeds wsl.exe, here into tar itself
    $code = Invoke-CmdLine 'tar.exe -xf - < "%CYBERTRON_TAR%"' $out
    Check 'untar via cmd stdin: exit code' $code 0
    $copy = Join-Path $out 'vm\blob.bin'
    Check 'binary file arrives' (Test-Path -LiteralPath $copy) $true
    if (Test-Path -LiteralPath $copy) {
        Check 'binary file is identical' ([Convert]::ToBase64String([IO.File]::ReadAllBytes($copy))) ([Convert]::ToBase64String($bytes))
    }
    Check 'excluded: .git' (Test-Path -LiteralPath (Join-Path $out '.git')) $false
    Check 'kept: .gitattributes' (Test-Path -LiteralPath (Join-Path $out '.gitattributes')) $true
    Check 'excluded: __pycache__' (Test-Path -LiteralPath (Join-Path $out 'a\__pycache__')) $false
    Check 'excluded: *.pyc' (Test-Path -LiteralPath (Join-Path $out 'a\m.pyc')) $false
    Check 'kept: *.py' (Test-Path -LiteralPath (Join-Path $out 'a\m.py')) $true
    Check 'failing command reports its exit code' (Invoke-CmdLine 'exit 7' $stage) 7

    $unix = Join-Path $stage 'boot.sh'
    Write-UnixFile $unix $BootstrapScript
    $written = [IO.File]::ReadAllBytes($unix)
    Check 'bootstrap has no CR' (@($written | Where-Object { $_ -eq 13 }).Count) 0
    Check 'bootstrap has no BOM' @($written[0], $written[1]) @(35, 33)
}
finally {
    Remove-Item Env:\CYBERTRON_TAR -ErrorAction SilentlyContinue
    Remove-Item Env:\CYBERTRON_OUT -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
}

# --- launcher ----------------------------------------------------------------
. (Join-Path $windowsDir 'Start-Cybertron.ps1')
Check 'dot-sourcing does not run the launcher' (Test-Path Function:\Start-KeepAlive) $true

$KeepAlivePidFile = Join-Path $env:TEMP ('cybertron-test-' + [Guid]::NewGuid().ToString('N') + '.pid')
$ConfigPath = Join-Path $env:TEMP ('cybertron-test-' + [Guid]::NewGuid().ToString('N') + '.json')
try {
    $r = Read-KeepAliveRecord
    Check 'keepalive: no file' @($r.id, $r.distro) @(0, '')
    Set-Content -LiteralPath $KeepAlivePidFile -Value '4242' -Encoding ASCII
    $r = Read-KeepAliveRecord
    Check 'keepalive: old one-line file' @($r.id, $r.distro) @(4242, '')
    Set-Content -LiteralPath $KeepAlivePidFile -Value @('4242', 'Cybertron') -Encoding ASCII
    $r = Read-KeepAliveRecord
    Check 'keepalive: two-line file' @($r.id, $r.distro) @(4242, 'Cybertron')
    Set-Content -LiteralPath $KeepAlivePidFile -Value @('junk', 'Cybertron') -Encoding ASCII
    Check 'keepalive: junk pid' (Read-KeepAliveRecord).id 0
    Check 'keepalive: junk pid -> no process' (Get-KeepAliveProcess) $null
    # a live process that is not wsl.exe is never treated as (or killed as) the keep-alive
    Set-Content -LiteralPath $KeepAlivePidFile -Value @([string]$PID, 'Cybertron') -Encoding ASCII
    Check 'keepalive: reused pid of another process' (Get-KeepAliveProcess) $null
    Stop-KeepAlive
    Check 'keepalive: stop removes the file' (Test-Path -LiteralPath $KeepAlivePidFile) $false
    Check 'keepalive: this script survived Stop-KeepAlive' ($null -ne (Get-Process -Id $PID)) $true

    Check 'stale: same distro' (Test-KeepAliveStale 'Cybertron' 'cybertron') $false
    Check 'stale: other distro' (Test-KeepAliveStale 'MyUbuntu' 'Cybertron') $true
    Check 'stale: unknown (old file)' (Test-KeepAliveStale '' 'Cybertron') $true
    Check 'cmdline: ours' (Test-KeepAliveCommandLine '"C:\WINDOWS\system32\wsl.exe" -d Cybertron --exec sleep infinity') $true
    Check 'cmdline: unknown' (Test-KeepAliveCommandLine '') $true
    Check 'cmdline: a user shell' (Test-KeepAliveCommandLine 'wsl.exe -d Ubuntu') $false

    $c = Read-GridConfig
    Check 'config: defaults' @($c.mode, $c.distro, $c.address, $c.port) @('wsl', 'Cybertron', 'localhost', 7717)
    Set-Content -LiteralPath $ConfigPath -Encoding ASCII -Value '{ "mode": "wsl", "distro": "MyUbuntu", "sshHost": "", "sshPort": 22, "address": "localhost", "port": 7800, "withNode": false, "keepWindowsDrives": false, "createdDistro": true }'
    $c = Read-GridConfig
    Check 'config: installer keys are tolerated' @($c.mode, $c.distro, $c.port) @('wsl', 'MyUbuntu', 7800)
    Set-Content -LiteralPath $ConfigPath -Encoding ASCII -Value '{ "mode": "wsl", "distro": "a; calc", "port": 7717 }'
    Check-Throws 'config: bad distro' { Read-GridConfig } '*Invalid distribution name*'
}
finally {
    Remove-Item -LiteralPath $KeepAlivePidFile -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $ConfigPath -Force -ErrorAction SilentlyContinue
}

# the local LLM host name refresh (pure parts)
Check 'launcher: gateway from route' (Get-DefaultGatewayFromRoute @('default via 172.30.96.1 dev eth0 proto kernel')) '172.30.96.1'
Check 'launcher: no default route' (Get-DefaultGatewayFromRoute @('172.30.96.0/20 dev eth0 proto kernel scope link src 172.30.98.229')) ''
$LocalLlmStatePath = Join-Path $env:TEMP ('cybertron-test-' + [Guid]::NewGuid().ToString('N') + '.json')
try {
    Check 'launcher: no local LLM state' (Read-LocalLlmState) $null
    Check 'launcher: nothing to do without state' (Update-LocalLlmHost @{ mode = 'wsl'; distro = 'Cybertron' }) ''
    Set-Content -LiteralPath $LocalLlmStatePath -Encoding ASCII -Value '{ "hostName": "windows-host.cybertron.internal", "network": "nat", "gateway": "172.30.96.1", "scriptPath": "C:\\x\\Setup-LocalLLM.ps1" }'
    $l = Read-LocalLlmState
    Check 'launcher: local LLM state' @($l.hostName, $l.network, $l.gateway) @('windows-host.cybertron.internal', 'nat', '172.30.96.1')
    Check 'launcher: same network -> no advice' (Get-LocalLlmAdvice $l 'nat' '172.30.96.1') ''
    Check 'launcher: new WSL address -> advice' ((Get-LocalLlmAdvice $l 'nat' '172.22.0.1') -like '*new address (172.22.0.1 instead of 172.30.96.1)*Setup-LocalLLM.ps1*') $true
    Check 'launcher: mode changed -> advice' ((Get-LocalLlmAdvice $l 'mirrored' '127.0.0.1') -like '*networking mode*') $true
    Check 'launcher: ssh mode is left alone' (Update-LocalLlmHost @{ mode = 'ssh'; distro = '' }) ''
    # a name that is not ours never reaches the root shell of the distribution
    Set-Content -LiteralPath $LocalLlmStatePath -Encoding ASCII -Value '{ "hostName": "x/d; rm -rf /", "network": "nat", "gateway": "172.30.96.1" }'
    Check 'launcher: unsafe host name is refused' (Read-LocalLlmState) $null
    Set-Content -LiteralPath $LocalLlmStatePath -Encoding ASCII -Value '{ "hostName": "localhost", "network": "nat" }'
    Check 'launcher: only .internal names' (Read-LocalLlmState) $null
}
finally {
    Remove-Item -LiteralPath $LocalLlmStatePath -Force -ErrorAction SilentlyContinue
}

# --- local LLM guide ---------------------------------------------------------
. (Join-Path $windowsDir 'Setup-LocalLLM.ps1')
Check 'dot-sourcing does not run the guide' (Test-Path Function:\Select-ModelTier) $true

$table = Read-ModelTable (Join-Path $windowsDir 'local-llm-models.json')
$reserve = [double]$table.desktop_reserve_gb
Check 'usable: 8 GB card' (Get-UsableGpuGb 8 $reserve) 7.0
Check 'usable: nothing' (Get-UsableGpuGb 0 $reserve) 0.0
Check 'tier: no GPU' (Select-ModelTier $table 0).id 'cpu'
Check 'tier: 4 GB card' (Select-ModelTier $table (Get-UsableGpuGb 4 $reserve)).id 'cpu'
Check 'tier: 6 GB card' (Select-ModelTier $table (Get-UsableGpuGb 6 $reserve)).id 'gpu-6'
Check 'tier: 8 GB card' (Select-ModelTier $table (Get-UsableGpuGb 8 $reserve)).id 'gpu-8'
Check 'tier: 8 GB card reporting 7.9' (Select-ModelTier $table (Get-UsableGpuGb 7.9 $reserve)).id 'gpu-8'
Check 'tier: 11 GB card' (Select-ModelTier $table (Get-UsableGpuGb 11 $reserve)).id 'gpu-8'
Check 'tier: 12 GB card' (Select-ModelTier $table (Get-UsableGpuGb 12 $reserve)).id 'gpu-12'
Check 'tier: 16 GB card' (Select-ModelTier $table (Get-UsableGpuGb 16 $reserve)).id 'gpu-16'
Check 'tier: 24 GB card' (Select-ModelTier $table (Get-UsableGpuGb 24 $reserve)).id 'gpu-24'
Check 'tier: 48 GB card' (Select-ModelTier $table (Get-UsableGpuGb 48 $reserve)).id 'gpu-32'
Check 'floor: cpu is below' ([bool](Select-ModelTier $table 0).below_floor) $true
Check 'floor: 8 GB is not' ([bool](Select-ModelTier $table 7).below_floor) $false
$tier = Select-ModelTier $table 23
Check 'table: model of the tier' (Find-TableModel $table $tier 'gpt-oss:20b').context_tokens 65536
Check 'table: model of a lower tier' (Find-TableModel $table $tier 'qwen3:4b').tag 'qwen3:4b'
Check 'table: unknown model' (Find-TableModel $table $tier 'nosuch:1b') $null
Check 'custom model: tools unknown' ([bool](New-CustomModel 'nosuch:1b').tools) $false
Check 'alias' (ConvertTo-AliasName 'qwen3:8b') 'cybertron-qwen3-8b'
Check 'alias: namespace' (ConvertTo-AliasName 'Someone/Model:Q4_K_M') 'cybertron-someone-model-q4_k_m'

Check 'gpu: nvidia-smi' @(@(ConvertFrom-NvidiaSmi @('NVIDIA GeForce RTX 4070, 12282', 'Tesla T4, 15360', 'garbage')) | ForEach-Object { $_.name + '=' + $_.memoryGb }) @('NVIDIA GeForce RTX 4070=12', 'NVIDIA Tesla T4=15')
Check 'gpu: kind nvidia' (Get-GpuKind 'NVIDIA GeForce RTX 3060') 'discrete'
Check 'gpu: kind radeon rx' (Get-GpuKind 'AMD Radeon RX 7900 XT') 'discrete'
Check 'gpu: kind radeon integrated' (Get-GpuKind 'AMD Radeon(TM) Graphics') 'integrated'
Check 'gpu: kind radeon 780M' (Get-GpuKind 'AMD Radeon 780M Graphics') 'integrated'
Check 'gpu: kind intel uhd' (Get-GpuKind 'Intel(R) UHD Graphics 770') 'integrated'
Check 'gpu: kind intel arc card' (Get-GpuKind 'Intel(R) Arc(TM) A770 Graphics') 'discrete'
Check 'gpu: kind intel arc built in' (Get-GpuKind 'Intel(R) Arc(TM) Graphics') 'integrated'
Check 'gpu: kind basic display' (Get-GpuKind 'Microsoft Basic Display Adapter') 'virtual'
Check 'gpu: kind remote display' (Get-GpuKind 'Microsoft Remote Display Adapter') 'virtual'
Check 'gpu: vendor by id' (Get-GpuVendor 'Some Card' 'PCI\VEN_10DE&DEV_2684') 'NVIDIA'
$gpus = @(
    @{ name = 'Intel(R) UHD Graphics'; vendor = 'Intel'; kind = 'integrated'; memoryGb = 16.0 },
    @{ name = 'NVIDIA A'; vendor = 'NVIDIA'; kind = 'discrete'; memoryGb = 8.0 },
    @{ name = 'NVIDIA B'; vendor = 'NVIDIA'; kind = 'discrete'; memoryGb = 24.0 },
    @{ name = 'Microsoft Basic Display Adapter'; vendor = 'unknown'; kind = 'virtual'; memoryGb = 0.0 }
)
Check 'gpu: largest discrete wins' (Select-BestGpu $gpus).name 'NVIDIA B'
Check 'gpu: integrated only -> none' (Select-BestGpu @($gpus[0], $gpus[3])) $null
Check 'memory: qword' (ConvertTo-MemoryBytes ([long]12884901888)) 12884901888
Check 'memory: dword above 2 GB' (ConvertTo-MemoryBytes ([int]-1073741824)) 3221225472
Check 'memory: bytes (8)' (ConvertTo-MemoryBytes ([BitConverter]::GetBytes([long]8589934592))) 8589934592
Check 'memory: bytes (4)' (ConvertTo-MemoryBytes ([BitConverter]::GetBytes([uint32]2147483648))) 2147483648
Check 'memory: missing' (ConvertTo-MemoryBytes $null) 0

Check 'ip: to number' (ConvertTo-IPv4Number '172.30.96.1') 2887671809
Check 'ip: from number' (ConvertFrom-IPv4Number 2887671809) '172.30.96.1'
Check 'ip: highest' (ConvertFrom-IPv4Number 4294967295) '255.255.255.255'
Check-Throws 'ip: not an address' { ConvertTo-IPv4Number '172.30.96.999' } '*Not an IPv4 address*'
$range = Get-SubnetRange '172.30.96.1' 20
Check 'subnet: cidr' $range.cidr '172.30.96.0/20'
Check 'subnet: bounds' @((ConvertFrom-IPv4Number $range.first), (ConvertFrom-IPv4Number $range.last)) @('172.30.96.0', '172.30.111.255')
Check 'subnet: everything else' @(Get-ComplementRanges $range.first $range.last) @('0.0.0.0-172.30.95.255', '172.30.112.0-255.255.255.255')
Check 'subnet: complement at the lower edge' @(Get-ComplementRanges 0 255) @('0.0.1.0-255.255.255.255')
Check-Throws 'subnet: absurd prefix' { Get-SubnetRange '172.30.96.1' 0 } '*prefix length*'
$v6 = '::-ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff'
Check 'block by remote: outside WSL, IPv6 included' @(Get-BlockRemoteAddresses '172.30.96.1' 20) @('0.0.0.0-172.30.95.255', '172.30.112.0-255.255.255.255', $v6)
Check 'block by local: every address but the WSL one' @(Get-BlockLocalAddresses '172.30.96.1') @('0.0.0.0-172.30.96.0', '172.30.96.2-255.255.255.255', $v6)
# like Get-WslHostAdapters when it finds nothing: its empty array reaches the caller as $null
function Get-Nothing { return @() }
$adapters = @(@{ alias = 'vEthernet (WSL)'; address = '172.30.96.1'; prefix = 20 })
Check 'adapter: found' (Find-WslHostAdapter $adapters '172.30.96.1').prefix 20
Check 'adapter: other address' (Find-WslHostAdapter $adapters '10.0.0.1') $null
Check 'adapter: none at all (arrives as null)' (Find-WslHostAdapter (Get-Nothing) '172.30.96.1') $null
Check 'adapter: empty list' (Find-WslHostAdapter @() '172.30.96.1') $null
$on = @(
    (New-Object PSObject -Property @{ Name = 'Domain'; Enabled = 'True'; AllowLocalFirewallRules = 'NotConfigured' }),
    (New-Object PSObject -Property @{ Name = 'Private'; Enabled = 'True'; AllowLocalFirewallRules = 'True' }),
    (New-Object PSObject -Property @{ Name = 'Public'; Enabled = 'True'; AllowLocalFirewallRules = 'NotConfigured' })
)
Check 'firewall profiles: enforcing' (Get-FirewallEnforcementProblem $on) ''
$off = @($on[0], $on[1], (New-Object PSObject -Property @{ Name = 'Public'; Enabled = 'False'; AllowLocalFirewallRules = 'NotConfigured' }))
Check 'firewall profiles: one off' (Get-FirewallEnforcementProblem $off) 'the Windows firewall is off for Public networks'
$gpo = @((New-Object PSObject -Property @{ Name = 'Domain'; Enabled = 'True'; AllowLocalFirewallRules = 'False' }))
Check 'firewall profiles: local rules ignored' ((Get-FirewallEnforcementProblem $gpo) -like '*ignore rules made on this PC for Domain*') $true
Check 'firewall profiles: none reported' ((Get-FirewallEnforcementProblem @()) -ne '') $true
$appRules = @(
    @{ name = 'ollama.exe (Public)'; program = 'C:\Users\u\AppData\Local\Programs\Ollama\ollama.exe'; action = 'Block'; direction = 'Inbound'; enabled = 'True' },
    @{ name = 'ollama.exe (Private)'; program = 'C:\Users\u\AppData\Local\Programs\Ollama\ollama.exe'; action = 'Allow'; direction = 'Inbound'; enabled = 'True' },
    @{ name = 'other'; program = 'C:\x\other.exe'; action = 'Block'; direction = 'Inbound'; enabled = 'True' },
    @{ name = 'disabled'; program = 'C:\x\ollama.exe'; action = 'Block'; direction = 'Inbound'; enabled = 'False' }
)
Check 'ollama block rules: only enabled inbound blocks of ollama' @(Select-OllamaBlockRules $appRules) @('ollama.exe (Public)')
Check 'ollama block rules: none' @(Select-OllamaBlockRules @()).Count 0
Check 'route: gateway' (Get-DefaultGatewayFromRoute @('default via 172.30.96.1 dev eth0 proto kernel')) '172.30.96.1'
Check 'route: mirrored has no usable gateway line' (Get-DefaultGatewayFromRoute @('junk')) ''

$h = ConvertFrom-OllamaHost ''
Check 'ollama host: not set' @($h.scope, $h.port) @('default', 11434)
$h = ConvertFrom-OllamaHost '127.0.0.1:11435'
Check 'ollama host: loopback + port' @($h.scope, $h.port) @('loopback', 11435)
$h = ConvertFrom-OllamaHost '0.0.0.0'
Check 'ollama host: all' @($h.scope, $h.port) @('all', 11434)
$h = ConvertFrom-OllamaHost 'http://0.0.0.0:8000/'
Check 'ollama host: url form' @($h.scope, $h.port) @('all', 8000)
$h = ConvertFrom-OllamaHost '[::]:11434'
Check 'ollama host: ipv6 all' @($h.scope, $h.port) @('all', 11434)
$h = ConvertFrom-OllamaHost '192.168.1.20'
Check 'ollama host: one address' @($h.scope, $h.host) @('other', '192.168.1.20')

Check 'wslconfig: default' (Get-WslConfigNetworkingMode @('[wsl2]', 'memory=8GB')) 'nat'
Check 'wslconfig: mirrored' (Get-WslConfigNetworkingMode @('# x', '[wsl2]', ' networkingMode = Mirrored ')) 'mirrored'
Check 'wslconfig: other section' (Get-WslConfigNetworkingMode @('[experimental]', 'networkingMode=mirrored')) 'nat'

Check 'models: installed' (Test-ModelInstalled @('qwen3:8b', 'llama3.1:latest') 'qwen3:8b') $true
Check 'models: latest is implied' (Test-ModelInstalled @('llama3.1:latest') 'llama3.1') $true
Check 'models: other size' (Test-ModelInstalled @('qwen3:8b') 'qwen3:14b') $false
Check 'tool arguments: right' (Test-AddArguments '{"b": 25, "a": 17}') $true
Check 'tool arguments: strings' (Test-AddArguments '{"a": "17", "b": "25"}') $true
Check 'tool arguments: wrong' (Test-AddArguments '{"a": 1, "b": 2}') $false
Check 'tool arguments: not JSON' (Test-AddArguments 'seventeen') $false

$base = Get-ProviderBaseUrl $LlmHostName 11434
Check 'provider: base url' $base 'http://windows-host.cybertron.internal:11434/v1'
$providers = @(
    (New-Object PSObject -Property @{ id = 1; name = 'DeepSeek'; base_url = 'https://api.deepseek.com/v1' }),
    (New-Object PSObject -Property @{ id = 5; name = 'renamed by the user'; base_url = ($base + '/') }),
    (New-Object PSObject -Property @{ id = 7; name = 'Local (Ollama on this PC)'; base_url = $base })
)
Check 'provider: remembered id' (Find-OwnProvider $providers 7 $base).id 7
Check 'provider: by address when the id is gone' (Find-OwnProvider $providers 99 $base).id 5
Check 'provider: none of ours' (Find-OwnProvider @($providers[0]) 7 $base) $null
Check 'provider: empty list' (Find-OwnProvider @() 0 $base) $null

Check 'firewall: marker' (Get-RuleMarker '172.30.96.1' 20 11434) 'cybertron-local-llm gateway=172.30.96.1 prefix=20 port=11434'
$ScriptPath = 'C:\Cybertron Folder\windows\Setup-LocalLLM.ps1'
Check 'firewall: elevated command' (Get-FirewallStepArguments 'add' '172.30.96.1' 20 11434 $true $false) '-NoProfile -ExecutionPolicy Bypass -File "C:\Cybertron Folder\windows\Setup-LocalLLM.ps1" -FirewallStep add -FirewallGateway 172.30.96.1 -FirewallPrefix 20 -FirewallPort 11434'
Check 'firewall: without the block rule' ((Get-FirewallStepArguments 'add' '172.30.96.1' 20 11434 $false $true) -like '* -FirewallNoBlock -FirewallHyperV') $true
Check 'firewall: remove command' ((Get-FirewallStepArguments 'remove' '' 0 0 $true $false) -like '* -FirewallStep remove') $true
Check 'winget command' ((Get-WingetCommand 'Ollama.Ollama') -join ' ') 'install --id Ollama.Ollama -e --source winget'

$StatePath = Join-Path $env:TEMP ('cybertron-test-' + [Guid]::NewGuid().ToString('N') + '.json')
$AppDir = $env:TEMP
try {
    $state = Read-State
    Check 'state: defaults' @($state.hostName, $state.port, $state.firewall, $state.providerId) @('windows-host.cybertron.internal', 11434, $false, 0)
    $state.gateway = '172.30.96.1'; $state.prefix = 20; $state.firewall = $true; $state.network = 'nat'
    $state.ollamaHostChanged = $true; $state.providerId = 7; $state.alias = 'cybertron-qwen3-8b'
    Save-State $state
    $again = Read-State
    Check 'state: round trip' @($again.gateway, $again.prefix, $again.firewall, $again.network, $again.ollamaHostChanged, $again.providerId, $again.alias) @('172.30.96.1', 20, $true, 'nat', $true, 7, 'cybertron-qwen3-8b')
    # ... and it is the file the launcher reads
    $LocalLlmStatePath = $StatePath
    $l = Read-LocalLlmState
    Check 'state: readable by the launcher' @($l.hostName, $l.network, $l.gateway) @('windows-host.cybertron.internal', 'nat', '172.30.96.1')
}
finally {
    Remove-Item -LiteralPath $StatePath -Force -ErrorAction SilentlyContinue
}

Write-Host ''
if ($script:Failures -gt 0) {
    Write-Host "$($script:Failures) of $($script:Checks) checks FAILED" -ForegroundColor Red
    exit 1
}
Write-Host "All $($script:Checks) checks passed" -ForegroundColor Green
exit 0
