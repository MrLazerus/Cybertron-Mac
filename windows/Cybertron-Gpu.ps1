<#
.SYNOPSIS
    The Windows side of "Use GPU" (Preview): the helper behind the switch in
    Settings. Not yet run on a real Windows PC with an NVIDIA card.

.DESCRIPTION
    Nobody has to run this file. Start-Cybertron.ps1 starts it in the background
    (-Mode helper) whenever Cybertron starts, and exactly one runs per account.
    It asks the grid whether Settings left a request, and it alone decides:

      - everything a call into a distribution returns is treated as hostile
        bytes: read up to a limit, compared with a fixed form as a whole, and
        never used as a command, a path or a format;
      - requests name no package, address, version, path or command;
      - what gets installed comes from gpu-install.json only, checked by size and
        SHA-256, and goes into a WSL distribution of its own ("Cybertron-GPU"),
        never into the one of the programs or another one of yours;
      - Off always works, needs nothing, and ends whatever is being done.

    No port is opened. The link between the two distributions runs through this
    script: two wsl.exe processes whose input and output are joined (-Mode relay).

    An administrator can lock Use GPU for everybody on the PC with the registry
    value LockGpu = 1 (DWORD) in HKLM\SOFTWARE\Policies\Cybertron.

.PARAMETER Mode
    status     what this PC can do, and whether Use GPU is on
    off        turn it off
    stop-all   end everything at once; nothing starts again before "clear"
    clear      allow it again after stop-all
    lock       no switch in Settings any more; unlock takes it back
    unlock
    helper, work, relay, end, uninstall   used by the other scripts
#>
[CmdletBinding()]
param(
    [ValidateSet('status', 'off', 'stop-all', 'clear', 'lock', 'unlock', 'helper', 'work', 'relay', 'end', 'uninstall')]
    [string]$Mode = 'status',
    [string]$Verb = '',
    [string]$Argument = '',
    [string]$RequestId = '',
    [string]$Who = 'page',
    [switch]$KeepJobs,
    [switch]$RemoveData
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
$env:WSL_UTF8 = '1'

$AppDir = Join-Path $env:LOCALAPPDATA 'Cybertron'
$ConfigPath = Join-Path $AppDir 'config.json'
$GpuDir = Join-Path $AppDir 'gpu'
$RunDir = Join-Path $GpuDir 'run'
$CountDir = Join-Path $GpuDir 'counts'
$DownloadDir = Join-Path $GpuDir 'downloads'
$DistroDir = Join-Path $GpuDir 'distro'
$ShareDir = Join-Path $AppDir 'gpu-share'
$ScriptPath = $MyInvocation.MyCommand.Path

$GpuDistro = 'Cybertron-GPU'
$GpuAccount = 'cybertron-gpu'
$GpuTool = '/opt/cybertron-gpu/bin/gpu-distro'
$GridCtl = '/opt/cybertron/vm/gridctl'
$GridFolder = '/run/cybertron-hostgpu'
$GridSocket = '/run/cybertron-hostgpu/link/link.sock'
$PolicyKey = 'HKLM:\SOFTWARE\Policies\Cybertron'
$MinMemoryGb = 16
$AwaySeconds = 600

# The same sentences as TEXTS in hostgpu/cybertron_hostgpu/detect.py.
$Texts = @{
    'ready'              = ''
    'nothing'            = 'Not available on this device.'
    'amd-preview'        = 'Preview: Cybertron sees this AMD card, but it cannot train on it yet.'
    'intel-experimental' = 'Experimental: Cybertron sees this Intel card, but it cannot train on it yet.'
    'cannot'             = "Can't train on this GPU."
    'memory'             = 'This card has too little memory to train models.'
    'driver'             = 'The NVIDIA driver is missing or too old. Install the newest one, then look here again.'
    'system'             = 'The Linux part of Windows (WSL) is too old for this. Update it, then look here again.'
    'not-yet'            = 'Use GPU is not in this version yet.'
}
$Notices = @{
    'on'      = 'Use GPU was turned on on this computer.'
    'install' = 'Cybertron is installing what Use GPU needs on this computer.'
    'model'   = 'Cybertron is downloading a model for Use GPU to this computer.'
    'removed' = 'Cybertron removed what it had installed for Use GPU on this computer.'
}

$GridDistro = 'Cybertron'       # replaced by the one in config.json
$script:Request = ''            # the id of the request that is being worked on
$script:Actor = $Who
$script:OffMark = '0'
$script:Failed = ''
$script:Tray = $null
$script:Told = ''
$script:OfferRefresh = $false
$script:OfferBase = ''
$script:OfferPrevious = @()
$script:Fails = 0
$script:Absent = 0
$script:AwaySince = $null

# ---------------------------------------------------------------------------
# Small things
# ---------------------------------------------------------------------------

function Get-Field($Object, [string]$Name, $Default) {
    if ($null -ne $Object) {
        $property = $Object.PSObject.Properties[$Name]
        if ($null -ne $property -and $null -ne $property.Value) { return $property.Value }
    }
    return $Default
}

function Initialize-GpuFolders {
    foreach ($folder in @($AppDir, $GpuDir, $RunDir, $CountDir)) {
        if (-not (Test-Path -LiteralPath $folder)) { [void](New-Item -ItemType Directory -Path $folder -Force) }
    }
}

function Write-Text([string]$Path, [string]$Text) {
    [IO.File]::WriteAllText($Path, $Text, (New-Object Text.UTF8Encoding($false)))
}

function Read-Text([string]$Path) {
    try { return [IO.File]::ReadAllText($Path).Trim() } catch { return '' }
}

function Remove-Quietly([string]$Path) {
    Remove-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
}

function Get-Sha256Text([byte[]]$Bytes) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return ([BitConverter]::ToString($sha.ComputeHash($Bytes))).Replace('-', '').ToLowerInvariant() }
    finally { $sha.Dispose() }
}

function Get-FileSha256([string]$Path) {
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}

# Comparisons of what comes from elsewhere use .NET directly: -match ignores
# case, and its $ also matches before a line end.
function Test-Form([string]$Text, [string]$Pattern) {
    return [regex]::IsMatch($Text, '\A(?:' + $Pattern + ')\z', [Text.RegularExpressions.RegexOptions]::CultureInvariant)
}
function Test-Hex([string]$Text, [int]$Length) { return (Test-Form $Text ('[0-9a-f]{' + $Length + '}')) }
function Test-ModelName([string]$Text) { return (Test-Form $Text '[a-z0-9][a-z0-9-]{0,39}') }

# A text in the form the offer allows.
function Get-PlainText([string]$Text) {
    $clean = [regex]::Replace($Text, '[^A-Za-z0-9 ().,+_-]', '')
    if ($clean.Length -gt 80) { $clean = $clean.Substring(0, 80) }
    return $clean
}

function Get-DetailText([string]$Text) {
    $clean = [regex]::Replace($Text, '[^ -~]', ' ')
    if ($clean.Length -gt 900) { $clean = $clean.Substring(0, 900) }
    return $clean
}

function New-Nonce {
    $bytes = New-Object byte[] 16
    $random = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $random.GetBytes($bytes) } finally { $random.Dispose() }
    Write-Text (Join-Path $RunDir 'nonce') (([BitConverter]::ToString($bytes)).Replace('-', '').ToLowerInvariant())
}

# For the record of the GPU part, which only the service writes: these lines
# wait for it. $Text is a sentence of ours, at most with a name from our tables.
function Write-GpuNote([string]$Kind, [string]$Text) {
    try {
        $line = [ordered]@{ at = [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ'); event = $Kind; text = $Text; who = $script:Actor } | ConvertTo-Json -Compress
        [IO.File]::AppendAllText((Join-Path $GpuDir 'audit-waiting.jsonl'), $line + "`n", (New-Object Text.UTF8Encoding($false)))
    }
    catch { }
}

# One plain line on the desktop with nothing to click. The texts are fixed.
function Show-Notice([string]$Key) {
    try {
        Add-Type -AssemblyName System.Windows.Forms
        Add-Type -AssemblyName System.Drawing
        $script:Tray = New-Object System.Windows.Forms.NotifyIcon
        $script:Tray.Icon = [System.Drawing.SystemIcons]::Information
        $script:Tray.Visible = $true
        $script:Tray.ShowBalloonTip(5000, 'Cybertron', $Notices[$Key], [System.Windows.Forms.ToolTipIcon]::Info)
    }
    catch { Write-GpuNote 'notify.failed' ('This computer did not show the notification: ' + $Notices[$Key]) }
}

# Counts one more; $false when there were $Limit in the last $Seconds.
function Test-Count([string]$Name, [int]$Limit, [int]$Seconds) {
    $file = Join-Path $CountDir $Name
    $now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
    $recent = @()
    foreach ($line in @((Read-Text $file) -split "`n")) {
        $at = [long]0
        if ([long]::TryParse($line.Trim(), [ref]$at) -and $at -gt ($now - $Seconds) -and $at -le $now) { $recent += $at }
    }
    $good = ($recent.Count -lt $Limit)
    if ($good) { $recent += $now }
    Write-Text $file ($recent -join "`n")
    return $good
}

# ---------------------------------------------------------------------------
# Calls into the distributions
# ---------------------------------------------------------------------------

# One program without a window: at most $MaxBytes of its output, and it is ended
# after $Seconds. Arguments are words without anything that needs quoting.
function Invoke-Bounded([string]$Exe, [string[]]$Arguments, $InputBytes, [int]$Seconds, [int]$MaxBytes) {
    foreach ($word in $Arguments) {
        if (-not (Test-Form $word '[A-Za-z0-9_./:=+,@-]+')) { throw 'An argument has an unexpected form.' }
    }
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $Exe
    $info.Arguments = ($Arguments -join ' ')
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardInput = $true
    $info.RedirectStandardOutput = $true
    $result = New-Object PSObject -Property @{ Code = -1; Bytes = (New-Object byte[] 0); Cut = $false }
    $memory = New-Object IO.MemoryStream
    $process = [Diagnostics.Process]::Start($info)
    try {
        $deadline = [DateTime]::UtcNow.AddSeconds($Seconds)
        if ($null -ne $InputBytes -and $InputBytes.Length -gt 0) {
            $sent = $process.StandardInput.BaseStream.WriteAsync($InputBytes, 0, $InputBytes.Length)
            if (-not $sent.Wait($Seconds * 1000)) { $result.Cut = $true; return $result }
        }
        $process.StandardInput.Close()
        $stream = $process.StandardOutput.BaseStream
        $buffer = New-Object byte[] 4096
        while ($true) {
            $left = [int]($deadline - [DateTime]::UtcNow).TotalMilliseconds
            $read = $stream.ReadAsync($buffer, 0, $buffer.Length)
            if ($left -le 0 -or -not $read.Wait($left)) { $result.Cut = $true; break }
            if ($read.Result -le 0) { break }
            $memory.Write($buffer, 0, $read.Result)
            if ($memory.Length -gt $MaxBytes) { $result.Cut = $true; break }
        }
        $result.Bytes = $memory.ToArray()
        if (-not $result.Cut -and $process.WaitForExit(5000)) { $result.Code = $process.ExitCode }
    }
    catch { $result.Code = -1 }
    finally {
        try { if (-not $process.HasExited) { $process.Kill() } } catch { }
        $process.Dispose()
    }
    return $result
}

# The answer as text when it is printable ASCII within its limit. Otherwise it
# is dropped: its length and hash are noted, not its text.
function Get-Answer($Result) {
    $good = -not $Result.Cut
    foreach ($byte in $Result.Bytes) {
        if ($byte -ne 10 -and $byte -ne 13 -and ($byte -lt 32 -or $byte -gt 126)) { $good = $false; break }
    }
    if ($good) {
        return New-Object PSObject -Property @{ Ok = ($Result.Code -eq 0); Dropped = $false; Text = [Text.Encoding]::ASCII.GetString($Result.Bytes).Trim() }
    }
    if ($Result.Bytes.Length -gt 0) { Write-Dropped $Result.Bytes }
    return New-Object PSObject -Property @{ Ok = $false; Dropped = ($Result.Bytes.Length -gt 0); Text = '' }
}

function Write-Dropped([byte[]]$Bytes) {
    Write-GpuNote 'vm.dropped' ('An answer that did not fit its form was dropped (' + $Bytes.Length + ' bytes, ' + (Get-Sha256Text $Bytes).Substring(0, 16) + ').')
    if (-not (Test-Count 'dropped' 20 3600)) { Write-Text (Join-Path $RunDir 'dropping') '1' }
}

function Invoke-Grid([string[]]$Words, $InputBytes = $null, [int]$Seconds = 30) {
    return (Get-Answer (Invoke-Bounded 'wsl.exe' (@('-d', $GridDistro, '-u', 'root', '--exec', $GridCtl) + $Words) $InputBytes $Seconds 4096))
}

function Invoke-GpuTool([string]$User, [string[]]$Words, $InputBytes = $null, [int]$Seconds = 60) {
    return (Get-Answer (Invoke-Bounded 'wsl.exe' (@('-d', $GpuDistro, '-u', $User, '--exec', $GpuTool) + $Words) $InputBytes $Seconds 16384))
}

function Invoke-Ctl([string[]]$Words, [int]$Seconds = 30) {
    return (Invoke-GpuTool $GpuAccount (@('ctl') + $Words) $null $Seconds)
}

# For files: cmd.exe connects the file with standard input, so that no
# PowerShell pipeline changes its bytes. The path goes through a variable.
function Send-FileTo([string]$Distro, [string]$User, [string[]]$Words, [string]$Path) {
    foreach ($word in (@($Distro, $User) + $Words)) {
        if (-not (Test-Form $word '[A-Za-z0-9_./=-]+')) { throw 'An argument has an unexpected form.' }
    }
    $env:CYBERTRON_GPU_FILE = $Path
    try {
        $line = 'wsl.exe -d ' + $Distro + ' -u ' + $User + ' --exec ' + ($Words -join ' ') + ' < "%CYBERTRON_GPU_FILE%"'
        return (Invoke-HiddenCmd $line)
    }
    finally { Remove-Item Env:\CYBERTRON_GPU_FILE -ErrorAction SilentlyContinue }
}

function Invoke-HiddenCmd([string]$CommandLine) {
    $cmd = Join-Path $env:SystemRoot 'System32\cmd.exe'
    $process = Start-Process -FilePath $cmd -ArgumentList ('/d /s /c "' + $CommandLine + '"') -WindowStyle Hidden -PassThru
    $null = $process.Handle
    $process.WaitForExit()
    return $process.ExitCode
}

# For wsl.exe itself (--import and the like), whose arguments can be paths.
function Invoke-Wsl([string[]]$Arguments) {
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $raw = & 'wsl.exe' @Arguments 2>&1
        $code = $LASTEXITCODE
    }
    finally { $ErrorActionPreference = $previous }
    $lines = @()
    foreach ($item in @($raw)) { if ($null -ne $item) { $lines += ([string]$item).Replace([string][char]0, '').Trim() } }
    return New-Object PSObject -Property @{ Code = $code; Lines = $lines }
}

function Test-GridRuns {
    # Asked first, because every other call would start the distribution.
    return (@((Invoke-Wsl @('-l', '--running', '-q')).Lines) -contains $GridDistro)
}

# ---------------------------------------------------------------------------
# Our distribution, and only ours
# ---------------------------------------------------------------------------

# The folder Windows keeps a distribution in, '' when there is none of that name.
function Get-DistroFolder([string]$Name) {
    $root = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss'
    if (-not (Test-Path -LiteralPath $root)) { return '' }
    foreach ($key in @(Get-ChildItem -LiteralPath $root -ErrorAction SilentlyContinue)) {
        if ([string]$key.GetValue('DistributionName', '') -ieq $Name) { return [string]$key.GetValue('BasePath', '') }
    }
    return ''
}

function Test-SameFolder([string]$One, [string]$Other) {
    if ($One -eq '' -or $Other -eq '') { return $false }
    $prefix = '\\?\'
    if ($One.StartsWith($prefix)) { $One = $One.Substring($prefix.Length) }
    if ($Other.StartsWith($prefix)) { $Other = $Other.Substring($prefix.Length) }
    return ($One.TrimEnd('\') -ieq $Other.TrimEnd('\'))
}

# The name alone proves nothing: it has to lie in the folder this script puts it in.
function Test-GpuDistro { return (Test-SameFolder (Get-DistroFolder $GpuDistro) $DistroDir) }

function Stop-GpuDistro { if (Test-GpuDistro) { [void](Invoke-Wsl @('--terminate', $GpuDistro)) } }

function Remove-GpuDistro {
    if (-not (Test-GpuDistro)) { return $true }
    [void](Invoke-Wsl @('--terminate', $GpuDistro))
    if ((Invoke-Wsl @('--unregister', $GpuDistro)).Code -ne 0) { return $false }
    Remove-Quietly (Join-Path $GpuDir 'installed-distro')
    return $true
}

# ---------------------------------------------------------------------------
# What this PC is
# ---------------------------------------------------------------------------

# Lines of: nvidia-smi --query-gpu=index,name,memory.total,memory.used,driver_version --format=csv,noheader,nounits
function ConvertFrom-GpuQuery([string]$Text) {
    $cards = @()
    foreach ($line in @($Text -split "`n")) {
        $parts = @($line.Split(',') | ForEach-Object { $_.Trim() })
        if ($parts.Count -ne 5 -or -not (Test-Form $parts[0] '[0-9]{1,3}') -or -not (Test-Form $parts[2] '[0-9]{1,8}')) { continue }
        $used = 0
        if (Test-Form $parts[3] '[0-9]{1,8}') { $used = [int]$parts[3] }
        $driver = ''
        if (Test-Form $parts[4] '[0-9]+(\.[0-9]+){1,3}') { $driver = $parts[4] }
        $cards += @{ index = [int]$parts[0]; name = $parts[1]; memoryGb = [int][math]::Round([int]$parts[2] / 1024); usedMb = $used; driver = $driver }
    }
    return $cards
}

function Get-NvidiaCards {
    $exe = Join-Path $env:SystemRoot 'System32\nvidia-smi.exe'
    if (-not (Test-Path -LiteralPath $exe)) { return @() }
    $answer = Get-Answer (Invoke-Bounded $exe @('--query-gpu=index,name,memory.total,memory.used,driver_version', '--format=csv,noheader,nounits') $null 20 8192)
    if (-not $answer.Ok) { return @() }
    return @(ConvertFrom-GpuQuery $answer.Text)
}

function Get-DisplayNames {
    try { return @(Get-CimInstance -ClassName Win32_VideoController -ErrorAction Stop | ForEach-Object { [string]$_.Name }) }
    catch { return @() }
}

function Get-WslVersionText {
    foreach ($line in @((Invoke-Wsl @('--version')).Lines)) {
        $found = [regex]::Match($line, '[0-9]+\.[0-9]+\.[0-9]+')
        if ($found.Success) { return $found.Value }
    }
    return ''
}

function Get-BestCard($Cards) {
    $best = $null
    foreach ($card in @($Cards)) {
        if ($null -ne $card -and ($null -eq $best -or $card.memoryGb -gt $best.memoryGb)) { $best = $card }
    }
    return $best
}

# A version nobody can read counts as too old.
function Test-Older([string]$Version, [string]$Wanted) {
    try { return ((New-Object Version($Version)) -lt (New-Object Version($Wanted))) } catch { return $true }
}

function New-Verdict([string]$Situation, [string]$Backend, [string]$Text) {
    return @{ situation = $Situation; backend = $Backend; text = $Texts[$Text] }
}

# The same rules as judge() in hostgpu/cybertron_hostgpu/detect.py.
function Get-Verdict($Cards, [string[]]$Names, [string]$Wsl, $Table) {
    $all = (@($Names) -join ' / ')
    $card = Get-BestCard $Cards
    if ($null -ne $card -or $all -match 'nvidia|geforce|quadro|\brtx\b') {
        $backend = 'windows-cuda-wsl'
        $driver = [string](Get-Field $Table 'min_driver' '')
        $system = [string](Get-Field $Table 'min_wsl' '')
        if ($null -eq $card) { return (New-Verdict 'no-driver' $backend 'driver') }
        if ($card.memoryGb -lt $MinMemoryGb) { return (New-Verdict 'too-little-memory' $backend 'memory') }
        if (-not (Test-Released $Table) -or $driver -eq '' -or $system -eq '') { return (New-Verdict 'not-yet' $backend 'not-yet') }
        if (Test-Older $card.driver $driver) { return (New-Verdict 'no-driver' $backend 'driver') }
        if (Test-Older $Wsl $system) { return (New-Verdict 'old-system' $backend 'system') }
        return (New-Verdict 'ready' $backend 'ready')
    }
    if ($all -match 'radeon\s+rx\s+[79]\d{3}\b') { return (New-Verdict 'not-yet' 'windows-rocm' 'amd-preview') }
    if ($all -match 'intel.*\barc\b') { return (New-Verdict 'wrong-gpu' 'none' 'intel-experimental') }
    if ($all -match '\bamd\b|radeon|\bintel\b') { return (New-Verdict 'wrong-gpu' 'none' 'cannot') }
    return (New-Verdict 'no-gpu' 'none' 'nothing')
}

# The card the verdict is about: many PCs have a second one in the processor.
# '' for none that counts.
function Get-CardName([string[]]$Names) {
    foreach ($pattern in @('nvidia|geforce|quadro|\brtx\b', 'radeon\s+rx\s+[79]\d{3}\b', 'intel.*\barc\b', '\bamd\b|radeon|\bintel\b')) {
        foreach ($name in @($Names)) { if ($name -match $pattern) { return $name } }
    }
    return ''
}

function Read-Table([string]$Name) {
    try {
        $table = [IO.File]::ReadAllText((Join-Path (Join-Path $ShareDir 'hostgpu') $Name)) | ConvertFrom-Json
        if ((Get-Field $table 'format' 0) -eq 1) { return $table }
    }
    catch { }
    return $null
}

function Test-Released($Table) { return ((Get-Field $Table 'released' $false) -eq $true) }

function Get-ThisPc {
    $table = Read-Table 'gpu-install.json'
    $cards = @(Get-NvidiaCards)
    $names = @(Get-DisplayNames)
    $verdict = Get-Verdict $cards $names (Get-WslVersionText) $table
    $card = Get-BestCard $cards
    $name = Get-CardName $names
    $memory = 0
    if ($null -ne $card) { $name = $card.name; $memory = $card.memoryGb }
    return @{ verdict = $verdict; name = $name; memoryGb = $memory; table = $table }
}

# ---------------------------------------------------------------------------
# Marks and processes
# ---------------------------------------------------------------------------

function Test-AdminLock {
    try { return ([int](Get-Field (Get-ItemProperty -LiteralPath $PolicyKey -ErrorAction Stop) 'LockGpu' 0) -ne 0) }
    catch { return $false }
}

# 'locked' or 'halted' when that keeps somebody from turning it on. A lock comes
# first: it also keeps the page from ending a halt.
function Get-Closed {
    if ((Test-AdminLock) -or (Test-Path -LiteralPath (Join-Path $GpuDir 'LOCK'))) { return 'locked' }
    if (Test-Path -LiteralPath (Join-Path $GpuDir 'HALT')) { return 'halted' }
    return ''
}

# A process is ours when its number and the moment it started are the noted ones.
function Save-Process([string]$Name, $Process) {
    Write-Text (Join-Path $RunDir ($Name + '.pid')) ([string]$Process.Id + ' ' + $Process.StartTime.Ticks)
}
function Get-SavedProcess([string]$Name) {
    $parts = @((Read-Text (Join-Path $RunDir ($Name + '.pid'))).Split(' '))
    $id = 0
    if ($parts.Count -ne 2 -or -not [int]::TryParse($parts[0], [ref]$id)) { return $null }
    $process = Get-Process -Id $id -ErrorAction SilentlyContinue
    if ($null -eq $process) { return $null }
    try { if ([string]$process.StartTime.Ticks -ne $parts[1] -or $process.HasExited) { return $null } } catch { return $null }
    return $process
}
function Test-Runs([string]$Name) { return ($null -ne (Get-SavedProcess $Name)) }
function Stop-Saved([string]$Name) {
    $process = Get-SavedProcess $Name
    if ($null -ne $process -and $process.Id -ne $PID) {
        # With everything it has started.
        $kill = Join-Path $env:SystemRoot 'System32\taskkill.exe'
        [void](Invoke-Bounded $kill @('/T', '/F', '/PID', [string]$process.Id) $null 15 65536)
        [void]$process.WaitForExit(5000)
    }
    if ($null -eq $process -or $process.Id -ne $PID) { Remove-Quietly (Join-Path $RunDir ($Name + '.pid')) }
}

# Held by one process of this account until it ends, however it ends.
function Enter-Single([string]$Name) {
    $account = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $mutex = New-Object Threading.Mutex($false, ('Global\Cybertron-' + $Name + '-' + $account))
    try { if ($mutex.WaitOne(0)) { return $mutex } }
    catch {
        # Its last holder was ended: it is ours now.
        if ($_.Exception.GetBaseException() -is [Threading.AbandonedMutexException]) { return $mutex }
        throw
    }
    $mutex.Dispose()
    return $null
}

function Start-Self([string]$Arguments) {
    $exe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    return (Start-Process -FilePath $exe -ArgumentList ('-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $ScriptPath + '" ' + $Arguments) -WindowStyle Hidden -PassThru)
}

function Get-OffMark { $mark = Read-Text (Join-Path $GpuDir 'off-mark'); if ($mark -eq '') { return '0' }; return $mark }
# May the work go on?
function Test-Still { return ((Get-OffMark) -eq $script:OffMark -and (Get-Closed) -eq '') }

# ---------------------------------------------------------------------------
# What the page is told
# ---------------------------------------------------------------------------

function Send-State([string]$What, [string]$Text) {
    return (Invoke-Grid @('gpu-host-state', $What) ([Text.Encoding]::ASCII.GetBytes($Text)) 20).Ok
}

function Send-Progress([string]$Phase, [long]$Done = 0, [long]$Total = 0, [string]$Failure = '', [string]$Detail = '') {
    $text = [ordered]@{ phase = $Phase; done = $Done; total = $Total; failure = $Failure; detail = (Get-DetailText $Detail); request = $script:Request } | ConvertTo-Json -Compress
    [void](Send-State 'progress' $text)
}

# The work ends here.
function Set-Failed([string]$Failure, [string]$Detail = '') {
    $script:Failed = $Failure
    Send-Progress 'failed' 0 0 $Failure $Detail
    Write-GpuNote 'failed' ('It did not work: ' + $Failure + '. ' + (Get-DetailText $Detail))
}

function Get-ListFiles($Table, [string]$List) {
    $files = @()
    foreach ($entry in @(Get-Field $Table $List @())) {
        foreach ($file in @(Get-Field $entry 'files' @())) { $files += $file }
    }
    return $files
}

# Names what the list wants installed: changes when any file of it does.
function Get-ListId($Table, [string]$List) {
    $hashes = @(Get-ListFiles $Table $List | ForEach-Object { [string](Get-Field $_ 'sha256' '') })
    return (Get-Sha256Text ([Text.Encoding]::ASCII.GetBytes($hashes -join "`n")))
}
function Test-Installed($Table, [string]$List) {
    return ((Test-GpuDistro) -and (Read-Text (Join-Path $GpuDir ('installed-' + $List))) -eq (Get-ListId $Table $List))
}
function Get-ModelMark([string]$Name) { return (Join-Path $GpuDir ('model-' + $Name)) }

function New-OfferItems($Table, [string]$List) {
    $items = @()
    foreach ($entry in @(Get-Field $Table $List @())) {
        $items += [ordered]@{
            name = [string](Get-Field $entry 'name' ''); title = (Get-PlainText (Get-Field $entry 'title' ''))
            version = (Get-PlainText (Get-Field $entry 'version' '')); size_mb = [int](Get-Field $entry 'size_mb' 0)
        }
    }
    return $items
}

# What this PC could install and do. A request to turn on carries the SHA-256 of
# exactly these bytes.
function New-OfferText($Pc, [string]$Closed) {
    $table = $Pc.table
    $situation = $Pc.verdict.situation
    $verbs = @('off')
    if ($Closed -ne '') { $situation = $Closed }
    if ($situation -eq 'halted') { $verbs += @('clear-halt', 'remove-install') }
    if ($situation -eq 'ready') {
        $verbs += @('on', 'test', 'model-add', 'model-remove', 'remove-install', 'clear-halt')
        if (@(Get-Field $table 'converter' @()).Count -gt 0) { $verbs += 'converter-add' }
    }
    $models = @()
    foreach ($entry in @(Get-Field (Read-Table 'gpu-models.json') 'models' @())) {
        $name = [string](Get-Field $entry 'name' '')
        if (-not (Test-ModelName $name)) { continue }
        $models += [ordered]@{
            name = $name; title = (Get-PlainText (Get-Field $entry 'title' '')); billions = (Get-Field $entry 'billions' 0)
            bits = [int](Get-Field $entry 'bits' 0); size_mb = [int](Get-Field $entry 'size_mb' 0)
            license = (Get-PlainText (Get-Field $entry 'license' '')); installed = (Test-Path -LiteralPath (Get-ModelMark $name))
        }
    }
    $converter = @(New-OfferItems $table 'converter')
    return ([ordered]@{
        format = 1; host_version = (Get-PlainText (Read-Text (Join-Path $ShareDir 'VERSION'))); verbs = $verbs
        backend = $Pc.verdict.backend; released = (Test-Released $table)
        device = [ordered]@{ name = (Get-PlainText $Pc.name); memory_gb = [int]$Pc.memoryGb; gpu_cores = 0 }
        install = @(New-OfferItems $table 'install'); converter = $converter; models = $models
        installed = (Test-Installed $table 'install')
        converter_installed = ($converter.Count -gt 0 -and (Test-Installed $table 'converter')); situation = $situation
    } | ConvertTo-Json -Compress -Depth 5)
}

# What the owner agreed to, without whether things are installed already. The files themselves count too.
function Get-OfferBase {
    $offer = Read-Text (Join-Path $RunDir 'offer.json')
    if ($offer -eq '') { return '' }
    $base = [regex]::Replace($offer, '"(installed|converter_installed)":(true|false)', '"$1":false')
    foreach ($name in @('gpu-install.json', 'gpu-models.json')) {
        $file = Join-Path (Join-Path $ShareDir 'hostgpu') $name
        if (Test-Path -LiteralPath $file -PathType Leaf) { $base += [char]10 + (Get-FileSha256 $file) }
        else { $base += [char]10 + 'missing' }
    }
    return $base
}

# Only a worker ended: keep earlier offers when the lists the owner saw are the same.
function Save-Offer([string]$Offer, [bool]$Refreshed) {
    $file = Join-Path $RunDir 'offer.json'
    $old = ''
    if (Test-Path -LiteralPath $file -PathType Leaf) { $old = Get-FileSha256 $file }
    Write-Text $file $Offer
    $base = Get-OfferBase
    if ($Refreshed -and $old -ne '' -and $base -ne '' -and $base -ceq $script:OfferBase) {
        if ($old -cne (Get-FileSha256 $file) -and @($script:OfferPrevious) -cnotcontains $old) {
            $script:OfferPrevious = @( @($script:OfferPrevious) + @($old) | Select-Object -Last 20)
        }
    }
    else { $script:OfferPrevious = @() }
    $script:OfferBase = $base
}

function Test-OfferAgreed([string]$Digest) {
    $file = Join-Path $RunDir 'offer.json'
    if ($Digest -ceq (Get-FileSha256 $file)) { return $true }
    if (@($script:OfferPrevious) -ccontains $Digest) {
        return ($script:OfferBase -ne '' -and (Get-OfferBase) -ceq $script:OfferBase)
    }
    return $false
}

function Get-FreeGb {
    try { return [int][math]::Floor((New-Object IO.DriveInfo([IO.Path]::GetPathRoot($GpuDir))).AvailableFreeSpace / 1GB) } catch { return 0 }
}

# Why it is off, for the server, until it is turned on again: 'owner' when
# somebody at this PC wanted that (then it does not turn it on again), 'failed'
# when it ended by itself. What the page asked for the server knows, and a
# program with sudo or an upgrade has a message of its own.
function Get-EndedMark { return (Join-Path $GpuDir 'ended') }
function Set-Ended([string]$Actor) {
    if ($Actor -eq 'page') { Remove-Quietly (Get-EndedMark) }
    elseif (@('terminal', 'stop-all', 'lock', 'stop', 'uninstall') -contains $Actor) { Write-Text (Get-EndedMark) 'owner' }
    elseif (@('sudo', 'upgrade', 'test') -contains $Actor -or (Get-Ended) -eq 'owner') { return }
    elseif (-not (Test-Path -LiteralPath (Join-Path $GpuDir 'COMEBACK'))) { Write-Text (Get-EndedMark) 'failed' }
}
function Get-Ended {
    $why = Read-Text (Get-EndedMark)
    if (@('owner', 'failed') -ccontains $why) { return $why }
    return ''
}

# The nonce a request has to carry, and a sign of life.
function Send-Beside {
    $used = 0
    $card = Get-BestCard (Get-NvidiaCards)
    if ($null -ne $card) { $used = [int][math]::Round($card.usedMb / 1024) }
    return (Send-State 'beside' ([ordered]@{ nonce = (Read-Text (Join-Path $RunDir 'nonce')); free_gb = (Get-FreeGb); memory_in_use_gb = $used; helper = $true; ended = (Get-Ended) } | ConvertTo-Json -Compress))
}

# @{ on; sudo } or $null when the grid did not say.
function Get-Link {
    $answer = Invoke-Grid @('gpu-link', 'status')
    if (-not $answer.Ok) { return $null }
    try { $data = $answer.Text | ConvertFrom-Json } catch { return $null }
    $on = Get-Field $data 'on' $null
    if ($on -isnot [bool] -or $null -eq $data.PSObject.Properties['sudo_programs']) { return $null }
    $names = @()
    foreach ($name in @($data.sudo_programs)) {
        if ($null -eq $name) { continue }
        if ($name -is [string] -and (Test-Form $name '[a-z0-9-]{1,40}')) { $names += $name } else { $names += 'a program' }
    }
    return @{ on = $on; sudo = ($names -join ', ') }
}

# ---------------------------------------------------------------------------
# The service and the link
# ---------------------------------------------------------------------------

function Get-LinkedMark { return (Join-Path $RunDir 'linked') }
function Test-On { return ((Test-Runs 'service') -and (Test-Path -LiteralPath (Get-LinkedMark))) }

# Our own files go in anew each time, so that they are always those beside this script.
function Send-Code {
    $tar = Join-Path $RunDir 'code.tar'
    $env:CYBERTRON_GPU_SHARE = Join-Path $ShareDir 'hostgpu'
    $env:CYBERTRON_GPU_TAR = $tar
    try {
        if ((Invoke-HiddenCmd 'tar.exe -cf "%CYBERTRON_GPU_TAR%" --exclude __pycache__ -C "%CYBERTRON_GPU_SHARE%" .') -ne 0) { return $false }
        return ((Send-FileTo $GpuDistro 'root' @($GpuTool, 'code') $tar) -eq 0)
    }
    finally {
        Remove-Item Env:\CYBERTRON_GPU_SHARE, Env:\CYBERTRON_GPU_TAR -ErrorAction SilentlyContinue
        Remove-Quietly $tar
    }
}

function Start-GpuService {
    if (Test-Runs 'service') { return $true }
    if (-not (Send-Code)) { return $false }
    [void](Invoke-GpuTool 'root' @('unmark', 'halt'))
    $waiting = Join-Path $GpuDir 'audit-waiting.jsonl'
    if ((Test-Path -LiteralPath $waiting) -and (Send-FileTo $GpuDistro $GpuAccount @($GpuTool, 'notes') $waiting) -eq 0) { Remove-Quietly $waiting }
    [void](Invoke-GpuTool $GpuAccount @('alive'))
    if (Test-Path -LiteralPath (Get-EndJobsMark)) {
        if (-not (Invoke-GpuTool 'root' @('mark', 'end-jobs')).Ok) { return $false }
        Remove-Quietly (Get-EndJobsMark)
    }
    # This process is also what keeps the distribution running.
    $process = Start-Process -FilePath 'wsl.exe' -ArgumentList ('-d ' + $GpuDistro + ' -u ' + $GpuAccount + ' --exec ' + $GpuTool + ' serve') -WindowStyle Hidden -PassThru
    Save-Process 'service' $process
    for ($try = 0; $try -lt 30; $try++) {
        if ((Invoke-Ctl @('--timeout', '2', 'status') 10).Ok) { return $true }
        if (-not (Test-Runs 'service')) { return $false }
        Start-Sleep -Milliseconds 500
    }
    return $false
}

# Asked first, so that it can note the last save; then ended, whatever it said.
function Stop-GpuService([string]$Actor, [bool]$Keep) {
    if (Test-Runs 'service') {
        $words = @('--who', $Actor, '--timeout', '40')
        if ($Keep) { $words += '--keep-jobs' }
        if ($Actor -eq 'stop-all') { $words = @('--who', $Actor, '--timeout', '12', 'stop-all') } else { $words += 'off' }
        [void](Invoke-Ctl $words 50)
    }
    Stop-Saved 'service'
    Stop-GpuDistro              # nothing of it can be left, and the card and the memory are free
}

function Disconnect-Gpu {
    Stop-Saved 'relay'
    if (Test-GridRuns) { [void](Invoke-Grid @('gpu-link', 'off') $null 20) }
    Remove-Quietly (Get-LinkedMark)
}

# A new key, the relay, and the server's signed hello. The key goes from one
# distribution to the other through this process; it is on no command line and in no file.
function Connect-Gpu([int]$Seconds) {
    Stop-Saved 'relay'
    if (-not (Invoke-Grid @('gpu-link', 'prepare', 'root')).Ok) { Set-Failed 'connection' "The programs' side is not ready."; return $false }
    $relay = Join-Path $ShareDir 'hostgpu\cybertron_hostgpu\relay.py'
    if ((Send-FileTo $GridDistro 'root' @('dd', ('of=' + $GridFolder + '/relay.py'), 'status=none') $relay) -ne 0) { Set-Failed 'connection' 'The connection could not be made.'; return $false }
    Write-Text (Get-LinkedMark) '1'         # from here on there is something to take back
    Save-Process 'relay' (Start-Self '-Mode relay')
    $there = $false
    for ($try = 0; $try -lt 30 -and -not $there; $try++) {
        Start-Sleep -Milliseconds 500
        $there = ((Invoke-Bounded 'wsl.exe' @('-d', $GridDistro, '-u', 'root', '--exec', 'test', '-S', $GridSocket) $null 15 4096).Code -eq 0)
    }
    if (-not $there) { Set-Failed 'connection' 'The connection could not be made.'; return $false }
    $key = (Invoke-Ctl @('--who', $script:Actor, 'accept')).Text
    if (-not (Test-Hex $key 64)) { Set-Failed 'other' 'The GPU part did not open.'; return $false }
    if (-not (Invoke-Grid @('gpu-link', 'on') ([Text.Encoding]::ASCII.GetBytes($key + "`n"))).Ok) {
        $link = Get-Link
        if ($null -ne $link -and $link.sudo -ne '') { Set-Failed 'sudo' $link.sudo } else { Set-Failed 'connection' "The programs' side did not take the connection." }
        return $false
    }
    if (-not (Invoke-Ctl @('hello', [string]$Seconds) ($Seconds + 15)).Ok) { Set-Failed 'connection' 'Cybertron did not answer in time.'; return $false }
    return $true
}

# -Mode relay: joins the two ends. Each block is written on at once: CopyTo
# would keep small ones in a buffer.
function Invoke-Relay {
    $ends = @()
    $starts = @(
        ('-d ' + $GridDistro + ' -u root --exec python3 -I ' + $GridFolder + '/relay.py listen ' + $GridSocket),
        ('-d ' + $GpuDistro + ' -u ' + $GpuAccount + ' --exec ' + $GpuTool + ' relay'))
    try {
        foreach ($arguments in $starts) {
            $info = New-Object System.Diagnostics.ProcessStartInfo
            $info.FileName = 'wsl.exe'
            $info.Arguments = $arguments
            $info.UseShellExecute = $false
            $info.CreateNoWindow = $true
            $info.RedirectStandardInput = $true
            $info.RedirectStandardOutput = $true
            $ends += [Diagnostics.Process]::Start($info)
        }
        Join-Streams @($ends[0].StandardOutput.BaseStream, $ends[1].StandardOutput.BaseStream) @($ends[1].StandardInput.BaseStream, $ends[0].StandardInput.BaseStream) { Test-Runs 'helper' }
    }
    finally {
        foreach ($process in $ends) { try { if (-not $process.HasExited) { $process.Kill() } } catch { } }
    }
}

# What is read from $Sources[n] goes to $Targets[n], until one of them ends or
# $StillWanted (asked every five seconds) says no.
function Join-Streams($Sources, $Targets, [scriptblock]$StillWanted) {
    $buffers = @((New-Object byte[] 65536), (New-Object byte[] 65536))
    $reads = New-Object 'System.Threading.Tasks.Task[]' 2
    foreach ($n in 0, 1) { $reads[$n] = $Sources[$n].ReadAsync($buffers[$n], 0, 65536) }
    $asked = [DateTime]::UtcNow
    try {
        while ($true) {
            $n = [Threading.Tasks.Task]::WaitAny($reads, 5000)
            if (([DateTime]::UtcNow - $asked).TotalSeconds -ge 5) {
                if (-not (& $StillWanted)) { return }
                $asked = [DateTime]::UtcNow
            }
            if ($n -lt 0) { continue }
            $size = $reads[$n].Result
            if ($size -le 0) { return }
            $Targets[$n].Write($buffers[$n], 0, $size)
            $Targets[$n].Flush()
            $reads[$n] = $Sources[$n].ReadAsync($buffers[$n], 0, 65536)
        }
    }
    catch { return }            # one end is gone
}

# ---------------------------------------------------------------------------
# Off, and the work
# ---------------------------------------------------------------------------

function Get-EndJobsMark { return (Join-Path $RunDir 'end-jobs') }

# Works always and in the middle of everything; asks nothing.
function Set-GpuOff([string]$Actor, [bool]$Keep = $false) {
    Initialize-GpuFolders
    $mark = [long]0
    [void][long]::TryParse((Get-OffMark), [ref]$mark)
    Write-Text (Join-Path $GpuDir 'off-mark') ([string]($mark + 1))
    if (-not $Keep) { Remove-Quietly (Join-Path $GpuDir 'COMEBACK') }
    # Jobs kept over an upgrade end too, also when no service runs to do it now
    # (ENDS_JOBS in service.py). Start-GpuService passes it on.
    if (-not $Keep -and @('page', 'terminal', 'lock', 'stop', 'stop-all', 'sudo', 'uninstall') -contains $Actor) {
        Write-Text (Get-EndJobsMark) '1'
    }
    Stop-Saved 'work'
    Set-Ended $Actor                        # before the rest, which can take a minute
    $linked = Test-Path -LiteralPath (Get-LinkedMark)
    Stop-GpuService $Actor $Keep
    if ($linked) { Disconnect-Gpu }
    # The work that was ended here can have left an unfinished step on the page.
    if ((Get-Ended) -eq 'owner' -and (Test-GridRuns)) { Send-Progress 'stopped' }
}

# The mark first, so that nothing starts again whatever hangs.
function Set-GpuHalt {
    Initialize-GpuFolders
    Write-Text (Join-Path $GpuDir 'HALT') '1'
    Set-GpuOff 'stop-all'
    Write-GpuNote 'halted' 'Everything was stopped.'
}

function Invoke-TurnOn {
    $closed = Get-Closed
    if ($closed -ne '') { Set-Failed $closed; return $false }
    $pc = Get-ThisPc
    if ($pc.verdict.situation -ne 'ready') { Set-Failed 'other' $pc.verdict.text; return $false }
    if (Test-On) { Send-Progress 'done' 1 1; return $true }
    $link = Get-Link
    if ($null -eq $link) { Set-Failed 'connection' "The programs' side is older than this computer's part. Upgrade Cybertron first."; return $false }
    if ($link.sudo -ne '') { Set-Failed 'sudo' $link.sudo; return $false }
    if (-not (Test-Count 'on' 10 3600)) { Set-Failed 'limit'; return $false }
    if (-not (Test-Installed $pc.table 'install')) { if (-not (Install-List $pc.table 'install')) { return $false } }
    Send-Progress 'starting'
    if (-not (Start-GpuService)) { Set-Failed 'other' 'The GPU part did not start.'; Stop-GpuService 'test' $false; return $false }
    if (-not (Invoke-GpuTest 'ready')) { Stop-GpuService 'test' $false; return $false }
    if (-not (Test-Still)) { Stop-GpuService 'test' $false; Send-Progress 'stopped'; return $false }
    Send-Progress 'starting' 1 2
    # Said before there is a connection, or the server takes the last end for the end of this one.
    $ended = Get-Ended
    if ($ended -ne '') { Remove-Quietly (Get-EndedMark); [void](Send-Beside) }
    if (-not (Connect-Gpu 15) -or -not (Test-Still)) {
        Stop-GpuService 'no-hello' $false
        Disconnect-Gpu
        if ($ended -ne '' -and (Test-Still)) { Write-Text (Get-EndedMark) $ended }
        if ($script:Failed -eq '') { Send-Progress 'stopped' }
        return $false
    }
    Write-GpuNote 'switch.on' 'Use GPU was turned on.'
    Send-Progress 'done' 1 1
    Show-Notice 'on'
    return $true
}

# 'ready' or 'test': the test of a service that runs.
function Invoke-GpuTest([string]$Word) {
    Send-Progress 'testing'
    $answer = Invoke-Ctl @('--who', $script:Actor, $Word) 3600
    $lines = @($answer.Text -split "`n" | ForEach-Object { $_.Trim() })
    $last = $lines[$lines.Count - 1]
    if ($last -ceq 'passed') { return $true }
    $found = [regex]::Match($last, '\Afailed (offline|mismatch|disk|sandbox|test|memory|other) (.*)\z')
    if ($found.Success) { Set-Failed $found.Groups[1].Value $found.Groups[2].Value } else { Set-Failed 'test' 'The test did not finish.' }
    return $false
}

function Invoke-TestAgain {
    $pc = Get-ThisPc
    if (-not (Test-Installed $pc.table 'install')) { Set-Failed 'other' 'Turn Use GPU on first: that installs what the test needs.'; return $false }
    $on = Test-On
    if ($on -and (Test-Job)) { Set-Failed 'other' 'A GPU job is running. Run the test when it is done.'; return $false }
    if (-not (Start-GpuService)) { Set-Failed 'other' 'The GPU part did not start.'; Stop-GpuService 'test' $false; return $false }
    $good = Invoke-GpuTest 'test'
    if (-not $on) { Stop-GpuService 'test' $false }
    if ($good) { Send-Progress 'done' 1 1 }
    return $good
}

function Get-ServiceFacts {
    $facts = @{}
    $answer = Invoke-Ctl @('--timeout', '5', 'status') 15
    if ($answer.Ok) {
        foreach ($line in @($answer.Text -split "`n")) {
            $at = $line.IndexOf('=')
            if ($at -gt 0) { $facts[$line.Substring(0, $at)] = $line.Substring($at + 1).Trim() }
        }
    }
    return $facts
}
function Test-Job {
    if (-not (Test-Runs 'service')) { return $false }
    $facts = Get-ServiceFacts
    return ($facts.ContainsKey('JOB') -and $facts['JOB'] -ne '')
}

# --- downloads and the install -----------------------------------------------

# Into a new name, looked at, and only then under its own. Nothing reads the
# file before its size and SHA-256 are the ones of our list.
function Get-ListedFile($File, [long]$Before, [long]$Total) {
    $sha = [string](Get-Field $File 'sha256' '')
    $url = [string](Get-Field $File 'url' '')
    $size = [long](Get-Field $File 'size' 0)
    if (-not (Test-Hex $sha 64) -or $size -le 0 -or -not (Test-Form $url 'https://[A-Za-z0-9._~/%+=-]+')) { Set-Failed 'other' 'The list of this version is damaged.'; return '' }
    $target = Join-Path $DownloadDir $sha
    if ((Test-Path -LiteralPath $target) -and (Get-Item -LiteralPath $target).Length -eq $size -and (Get-FileSha256 $target) -eq $sha) { return $target }
    $fresh = $target + '.new'
    Remove-Quietly $target
    Remove-Quietly $fresh
    $curl = Join-Path $env:SystemRoot 'System32\curl.exe'
    $process = Start-Process -FilePath $curl -WindowStyle Hidden -PassThru -ArgumentList ('-q -fL --proto =https --retry 2 --connect-timeout 30 --speed-limit 1000 --speed-time 60 --max-filesize ' + $size + ' -sS -o "' + $fresh + '" ' + $url)
    $null = $process.Handle
    while (-not $process.WaitForExit(3000)) {
        $have = [long]0
        try { $have = (Get-Item -LiteralPath $fresh -ErrorAction Stop).Length } catch { }
        Send-Progress 'downloading' ($Before + $have) $Total
        if (-not (Test-Still)) { try { $process.Kill() } catch { } }
    }
    $code = $process.ExitCode
    if (-not (Test-Still)) { Remove-Quietly $fresh; Send-Progress 'stopped'; return '' }
    if ($code -ne 0) {
        Remove-Quietly $fresh
        if ($code -eq 23) { Set-Failed 'disk' } elseif ($code -eq 63) { Set-Failed 'mismatch' } else { Set-Failed 'offline' }
        return ''
    }
    if ((Get-Item -LiteralPath $fresh).Length -ne $size -or (Get-FileSha256 $fresh) -ne $sha) { Remove-Quietly $fresh; Set-Failed 'mismatch'; return '' }
    Move-Item -LiteralPath $fresh -Destination $target -Force
    return $target
}

# All files of a list. $null when one is missing; then the failure was told.
function Get-ListedFiles($Files) {
    $total = [long]0
    foreach ($file in @($Files)) { $total += [long](Get-Field $file 'size' 0) }
    # Downloaded, sent over and unpacked: three times the space, and some to spare.
    if ((Get-FreeGb) -lt ($total * 3 / 1GB + 6)) { Set-Failed 'disk'; return $null }
    if (-not (Test-Path -LiteralPath $DownloadDir)) { [void](New-Item -ItemType Directory -Path $DownloadDir -Force) }
    Send-Progress 'downloading' 0 $total
    $paths = @{}
    $done = [long]0
    foreach ($file in @($Files)) {
        $path = Get-ListedFile $file $done $total
        if ($path -eq '') { return $null }
        $paths[[string]$file.sha256] = $path
        $done += [long]$file.size
    }
    return $paths
}

# Makes our distribution from the listed root file system when it is not there.
function Install-GpuDistro([string]$RootFile, [string]$RootSha) {
    if ((Get-DistroFolder $GpuDistro) -ne '' -and -not (Test-GpuDistro)) {
        Set-Failed 'other' 'There is already another Linux distribution called Cybertron-GPU. Cybertron does not touch it. Rename or remove it first.'
        return $false
    }
    # Ours, but its setup never finished: nothing of value can be in it.
    if ((Test-GpuDistro) -and -not (Test-Path -LiteralPath (Join-Path $GpuDir 'installed-distro'))) { [void](Remove-GpuDistro) }
    if (-not (Test-GpuDistro)) {
        if (-not (Test-Path -LiteralPath $DistroDir)) { [void](New-Item -ItemType Directory -Path $DistroDir -Force) }
        if ((Invoke-Wsl @('--import', $GpuDistro, $DistroDir, $RootFile, '--version', '2')).Code -ne 0 -or -not (Test-GpuDistro)) { Set-Failed 'other' 'The Linux part for the GPU could not be made.'; return $false }
    }
    $tool = Join-Path $ShareDir 'gpu-distro.sh'
    $unix = Join-Path $RunDir 'gpu-distro'
    Write-Text $unix ([IO.File]::ReadAllText($tool).Replace("`r`n", "`n"))
    $good = ((Invoke-Bounded 'wsl.exe' @('-d', $GpuDistro, '-u', 'root', '--exec', 'mkdir', '-p', '/opt/cybertron-gpu/bin') $null 120 4096).Code -eq 0)
    $good = ($good -and (Send-FileTo $GpuDistro 'root' @('dd', ('of=' + $GpuTool), 'status=none') $unix) -eq 0)
    $good = ($good -and (Invoke-Bounded 'wsl.exe' @('-d', $GpuDistro, '-u', 'root', '--exec', 'chmod', '755', $GpuTool) $null 30 4096).Code -eq 0)
    $good = ($good -and (Invoke-GpuTool 'root' @('setup')).Ok)
    Remove-Quietly $unix
    if (-not $good) { Set-Failed 'other' 'The Linux part for the GPU could not be prepared.'; return $false }
    Stop-GpuDistro              # its settings (no Windows drives, no Windows programs) count from the next start
    Write-Text (Join-Path $GpuDir 'installed-distro') $RootSha
    return $true
}

function Send-ListedFiles($Files, $Paths) {
    foreach ($file in @($Files)) {
        if (-not (Test-Still)) { Send-Progress 'stopped'; return $false }
        if ((Send-FileTo $GpuDistro 'root' @($GpuTool, 'take', [string]$file.sha256, [string][long]$file.size) $Paths[[string]$file.sha256]) -ne 0) { Set-Failed 'disk'; return $false }
    }
    return $true
}

# 'install' or 'converter', only from the fixed list, only into our distribution.
function Install-List($Table, [string]$List) {
    if (-not (Test-Released $Table)) { Set-Failed 'other' 'Use GPU is not in this version yet.'; return $false }
    $files = @(Get-ListFiles $Table $List)
    if ($files.Count -eq 0) { Set-Failed 'other' 'There is nothing to install in this version.'; return $false }
    $root = @($files | Where-Object { (Get-Field $_ 'kind' '') -ceq 'rootfs' })
    $rest = @($files | Where-Object { (Get-Field $_ 'kind' '') -cne 'rootfs' })
    $plan = ''
    foreach ($file in $rest) {
        $words = @([string](Get-Field $file 'kind' ''), [string](Get-Field $file 'sha256' ''), [string](Get-Field $file 'name' ''), [string](Get-Field $file 'package' '-'), [string](Get-Field $file 'version' '-'))
        foreach ($word in $words) { if (-not (Test-Form $word '[A-Za-z0-9._+-]+')) { Set-Failed 'other' 'The list of this version is damaged.'; return $false } }
        $plan += ($words -join ' ') + "`n"
    }
    if ($List -eq 'install' -and $root.Count -ne 1) { Set-Failed 'other' 'The list of this version is damaged.'; return $false }
    if (-not (Test-Count 'installs' 3 86400)) { Set-Failed 'limit'; return $false }
    Write-GpuNote 'install' 'What Use GPU needs is being installed.'
    Show-Notice 'install'
    $paths = Get-ListedFiles $files
    if ($null -eq $paths) { return $false }
    Send-Progress 'installing'
    Remove-Quietly (Join-Path $GpuDir ('installed-' + $List))
    if ($List -eq 'install') {
        if (-not (Install-GpuDistro $paths[[string]$root[0].sha256] ([string]$root[0].sha256))) { return $false }
    }
    if (-not (Send-ListedFiles $rest $paths)) { return $false }
    $answer = Invoke-GpuTool 'root' @('install', $List) ([Text.Encoding]::ASCII.GetBytes($plan)) 3600
    if (-not (Test-Still)) { Send-Progress 'stopped'; return $false }
    if (-not $answer.Ok -or -not (Send-Code)) { Set-Failed 'other' 'The downloaded files could not be installed.'; return $false }
    foreach ($path in $paths.Values) { Remove-Quietly $path }
    Write-Text (Join-Path $GpuDir ('installed-' + $List)) (Get-ListId $Table $List)
    Write-GpuNote 'installed' 'What Use GPU needs is installed.'
    return $true
}

# The tools go; models, results and the record stay in our distribution.
function Uninstall-Tools {
    Set-GpuOff $script:Actor
    $script:OffMark = Get-OffMark
    Send-Progress 'removing'
    if ((Test-GpuDistro) -and -not (Invoke-GpuTool 'root' @('remove-install') $null 300).Ok) { Set-Failed 'other' 'Not everything could be removed.'; return $false }
    foreach ($name in @('installed-install', 'installed-converter')) { Remove-Quietly (Join-Path $GpuDir $name) }
    Stop-GpuDistro
    Write-GpuNote 'removed' 'What was installed for Use GPU was removed. Models, results and the record stay.'
    Show-Notice 'removed'
    Send-Progress 'done' 1 1
    return $true
}

# The name of a request is only compared with our list, never used.
function Get-ListedModel([string]$Name) {
    foreach ($entry in @(Get-Field (Read-Table 'gpu-models.json') 'models' @())) {
        if ([string](Get-Field $entry 'name' '') -ceq $Name -and (Test-ModelName $Name)) { return $entry }
    }
    return $null
}

function Add-Model([string]$Wanted) {
    $entry = Get-ListedModel $Wanted
    if ($null -eq $entry) { Set-Failed 'other' 'This model is not on the list.'; return $false }
    $name = [string]$entry.name
    if (-not (Test-Installed (Read-Table 'gpu-install.json') 'install')) { Set-Failed 'other' 'Turn Use GPU on first.'; return $false }
    if (Test-Path -LiteralPath (Get-ModelMark $name)) { Send-Progress 'done' 1 1; return $true }
    if (-not (Test-Count 'models' 5 86400)) { Set-Failed 'limit'; return $false }
    $files = @(Get-Field $entry 'files' @())
    $plan = ''
    foreach ($file in $files) {
        $fileName = [string](Get-Field $file 'name' '')
        if (-not (Test-Form $fileName '[A-Za-z0-9_][A-Za-z0-9._-]*')) { Set-Failed 'other' 'The list of this version is damaged.'; return $false }
        $plan += [string](Get-Field $file 'sha256' '') + ' ' + $fileName + "`n"
    }
    if ($plan -eq '') { Set-Failed 'other' 'The list of this version is damaged.'; return $false }
    Write-GpuNote 'model.download' ('A model is being downloaded: ' + $name + '.')
    Show-Notice 'model'
    $paths = Get-ListedFiles $files
    if ($null -eq $paths) { return $false }
    Send-Progress 'checking'
    if (-not (Send-Code)) { Set-Failed 'other' 'The GPU part did not answer.'; return $false }
    if (-not (Send-ListedFiles $files $paths)) { return $false }
    if (-not (Invoke-GpuTool 'root' @('add-model', $name) ([Text.Encoding]::ASCII.GetBytes($plan)) 1800).Ok) { Set-Failed 'mismatch' 'The model is not one that can be used.'; return $false }
    foreach ($path in $paths.Values) { Remove-Quietly $path }
    Write-Text (Get-ModelMark $name) '1'
    Write-GpuNote 'model.added' ('A model was added: ' + $name + '.')
    Send-Progress 'done' 1 1
    return $true
}

function Remove-Model([string]$Wanted) {
    $entry = Get-ListedModel $Wanted
    if ($null -eq $entry) { Set-Failed 'other' 'This model is not on the list.'; return $false }
    if (Test-Job) { Set-Failed 'other' 'A GPU job is running. Remove the model when it is done.'; return $false }
    Send-Progress 'removing'
    if ((Test-GpuDistro) -and -not (Invoke-GpuTool 'root' @('remove-model', [string]$entry.name) $null 300).Ok) { Set-Failed 'other' 'The model could not be removed.'; return $false }
    Remove-Quietly (Get-ModelMark ([string]$entry.name))
    Write-GpuNote 'model.removed' ('A model was removed: ' + [string]$entry.name + '.')
    Send-Progress 'done' 1 1
    return $true
}

function Clear-Halt {
    Remove-Quietly (Join-Path $GpuDir 'HALT')
    Write-GpuNote 'clear' 'Use GPU may be turned on again.'
}

function Invoke-Relink {
    $link = Get-Link
    if ($null -ne $link -and $link.sudo -ne '') {
        Stop-GpuService 'sudo' $false
        Disconnect-Gpu
        Send-Progress 'stopped' 0 0 'sudo' $link.sudo
        return $false
    }
    Send-Progress 'starting'
    $good = Connect-Gpu 120
    if (-not $good -or -not (Test-Still)) {
        Stop-GpuService 'link' $false
        Disconnect-Gpu
        if (Test-Still) { Set-Ended 'link' }
        if ($script:Failed -eq '') { Send-Progress 'stopped' }
        return $false
    }
    Write-GpuNote 'relink' 'The connection to the programs was made again.'
    Send-Progress 'done' 1 1
    return $true
}

# -Mode work: one piece of work beside the helper, which goes on listening for
# Off and ends this process for it.
function Invoke-Work([string]$What, [string]$Word) {
    $single = Enter-Single 'gpu-work'
    if ($null -eq $single) { Send-Progress 'failed' 0 0 'other' 'Something else is still being done on this computer. Try again in a minute.'; return }
    try {
        $script:OffMark = Get-OffMark
        switch ($What) {
            'on' { [void](Invoke-TurnOn) }
            'test' { [void](Invoke-TestAgain) }
            'model-add' { [void](Add-Model $Word) }
            'model-remove' { [void](Remove-Model $Word) }
            'converter-add' {
                $table = Read-Table 'gpu-install.json'
                if (-not (Test-Installed $table 'install')) { Set-Failed 'other' 'Turn Use GPU on first.' }
                elseif (Test-Job) { Set-Failed 'other' 'A GPU job is running. Add the converter when it is done.' }
                elseif (Install-List $table 'converter') { Send-Progress 'done' 1 1 }
            }
            'remove-install' { [void](Uninstall-Tools) }
            'clear-halt' { Clear-Halt; Send-Progress 'done' 1 1 }
            'relink' { [void](Invoke-Relink) }
            # Windows files are replaced by the installer, which the offer says by leaving this word out.
            default { Set-Failed 'other' 'This computer cannot do that.' }
        }
    }
    catch {
        Set-Failed 'other' $_.Exception.Message
        if ($What -eq 'on' -or $What -eq 'relink') { Stop-GpuService 'test' $false; Disconnect-Gpu }
        if ($What -eq 'relink' -and (Test-Still)) { Set-Ended 'link' }
    }
    finally {
        if ($null -ne $script:Tray) { Start-Sleep -Seconds 5; try { $script:Tray.Dispose() } catch { } }
        $single.ReleaseMutex()
    }
}

# ---------------------------------------------------------------------------
# The helper
# ---------------------------------------------------------------------------

function Start-Work([string]$Id, [string]$Actor, [string]$What, [string]$Word) {
    $arguments = '-Mode work -Verb ' + $What + ' -Who ' + $Actor
    if ($Id -ne '') { $arguments += ' -RequestId ' + $Id }
    if ($Word -ne '') { $arguments += ' -Argument ' + $Word }
    Save-Process 'work' (Start-Self $arguments)
}

# @{ verb; id; nonce; argument } or $null: everything that is not exactly one of
# the fixed forms.
function ConvertFrom-Request([string]$Line) {
    if ($Line.Length -gt 256 -or -not (Test-Form $Line '[a-z0-9 -]+')) { return $null }
    $words = @($Line.Split(' '))
    while ($words.Count -lt 4) { $words += '' }
    $request = @{ verb = $words[0]; id = $words[1]; nonce = $words[2]; argument = $words[3] }
    $id = '[0-9a-f]{16}'
    $nonce = '[0-9a-f]{32}'
    $forms = @(
        ('off ' + $id),
        ('(test|remove-install|clear-halt) ' + $id + ' ' + $nonce),
        ('(on|converter-add|host-update) ' + $id + ' ' + $nonce + ' [0-9a-f]{64}'),
        ('(model-add|model-remove) ' + $id + ' ' + $nonce + ' [a-z0-9][a-z0-9-]{0,39}'))
    foreach ($form in $forms) { if (Test-Form $Line $form) { return $request } }
    return $null
}

function Receive-Request([string]$Line) {
    if ($Line -eq '') { return }
    $request = ConvertFrom-Request $Line
    if ($null -eq $request) { Write-Dropped ([Text.Encoding]::UTF8.GetBytes($Line)); return }
    $script:Request = $request.id
    $closed = Get-Closed
    if ($request.verb -ceq 'off') {             # no nonce, no count, no lock: it only takes access away
        Write-GpuNote 'request' 'Settings asked to turn Use GPU off.'
        Set-GpuOff 'page'
        Send-Progress 'stopped'
    }
    elseif ($request.nonce -cne (Read-Text (Join-Path $RunDir 'nonce'))) {
        Write-GpuNote 'request.old' 'A request was too old. Nothing was done.'
        if (-not (Test-Runs 'work')) { Send-Progress 'failed' 0 0 'changed' }
    }
    elseif ($closed -eq 'locked' -or (Test-Runs 'work')) { Write-GpuNote 'request.ignored' 'A request was not taken, because Use GPU is locked or busy.' }
    elseif (-not (Test-Count 'requests' 30 3600)) { Send-Progress 'failed' 0 0 'limit' }
    elseif ($closed -eq 'halted' -and @('clear-halt', 'remove-install') -cnotcontains $request.verb) { Send-Progress 'failed' 0 0 'halted' }
    elseif (@('on', 'converter-add') -ccontains $request.verb -and -not (Test-OfferAgreed $request.argument)) {
        Send-Progress 'failed' 0 0 'changed'
        $script:Told = ''
    }
    else {
        Write-GpuNote 'request' ('Settings asked for: ' + $request.verb + '.')
        Start-Work $request.id 'page' $request.verb $request.argument
    }
    $script:Request = ''
    New-Nonce                                   # each one works once
}

# While it is on: the service, the relay, and the rule about sudo.
function Watch-Gpu {
    if (-not (Test-Path -LiteralPath (Get-LinkedMark))) { return }
    if (-not (Test-Runs 'service')) {
        Write-GpuNote 'service.gone' 'The GPU part ended.'
        Set-Ended 'ended'
        Stop-GpuDistro
        Disconnect-Gpu
        Send-Progress 'stopped'
        return
    }
    [void](Invoke-GpuTool $GpuAccount @('alive'))
    $facts = Get-ServiceFacts
    if ($facts.ContainsKey('STATE') -and @('halted', 'off') -ccontains $facts['STATE']) {
        $failure = ''
        if ($facts['STATE'] -ceq 'halted') { Write-Text (Join-Path $GpuDir 'HALT') '1'; $failure = 'halted'; Set-Ended 'stop-all' }
        Set-GpuOff 'ended'
        Send-Progress 'stopped' 0 0 $failure
        return
    }
    $link = Get-Link
    if ($null -eq $link) { return }
    if ($link.sudo -ne '') {
        Set-GpuOff 'sudo'
        Send-Progress 'stopped' 0 0 'sudo' $link.sudo
    }
    elseif (-not $link.on -or -not (Test-Runs 'relay')) { Start-Work '' 'link' 'relink' '' }
}

# A call into the grid failed: it may be restarting, or be an older one without these words.
function Wait-AfterLoss {
    $script:Told = ''
    $script:Fails++
    if ($script:Fails -ge 3 -and (Test-GridRuns)) {
        # An older grid has no rule against sudo beside the GPU, so it must not stay on there.
        if (Test-On) { Set-GpuOff 'link' }
        Start-Sleep -Seconds 60
    }
    else { Start-Sleep -Seconds 5 }
}

# The lock of this PC also counts among the programs. There an administrator can
# have set one as well, so only a lock that this script has set is taken back.
function Sync-GridLock([bool]$Locked) {
    $mark = Join-Path $GpuDir 'grid-lock'
    $ours = Test-Path -LiteralPath $mark
    if (-not $Locked) {
        if ($ours -and (Invoke-Grid @('feature-lock', 'gpu', 'off')).Ok) { Remove-Quietly $mark }
        return
    }
    if (-not $ours) {
        $answer = Invoke-Grid @('feature-lock')
        if (-not $answer.Ok) { return }
        try { $locks = Get-Field ($answer.Text | ConvertFrom-Json) 'locks' $null } catch { return }
        if ((Get-Field $locks 'gpu' $null) -ne $false) { return }      # somebody else's, or not known
    }
    if ((Invoke-Grid @('feature-lock', 'gpu', 'on')).Ok) { Write-Text $mark '1' }
}

# One turn; $false ends the helper.
function Invoke-Round {
    if (-not (Test-Path -LiteralPath $GpuDir)) { return $false }
    if (-not (Test-GridRuns)) {
        $script:Told = ''
        $script:Absent++
        if (Test-On) {                          # it may come back: a job is worth ten minutes
            if ($null -eq $script:AwaySince) { $script:AwaySince = [DateTime]::UtcNow }
            [void](Invoke-GpuTool $GpuAccount @('alive'))
            if (([DateTime]::UtcNow - $script:AwaySince).TotalSeconds -ge $AwaySeconds) { Set-GpuOff 'link'; return $false }
        }
        elseif ($script:Absent -ge 2) { return $false }
        Start-Sleep -Seconds 5
        return $true
    }
    $script:Absent = 0
    $script:AwaySince = $null
    $working = Test-Runs 'work'
    if (-not $working -and (Test-Path -LiteralPath (Join-Path $RunDir 'work.pid'))) {
        Remove-Quietly (Join-Path $RunDir 'work.pid')
        $script:OfferRefresh = $true            # what is installed may have changed: a new offer, the same unused nonce
    }
    $closed = Get-Closed
    $admin = Test-AdminLock
    if ($script:Told -ne ('told ' + $closed + $admin) -or $script:OfferRefresh) {
        $refreshed = $script:Told -eq ('told ' + $closed + $admin)
        if (-not $refreshed) { New-Nonce }      # a worker ending leaves the unused nonce valid
        $script:OfferRefresh = $false
        $offer = New-OfferText (Get-ThisPc) $closed
        Save-Offer $offer $refreshed
        if (-not (Send-State 'offer' $offer)) { Wait-AfterLoss; return $true }
        Sync-GridLock ($closed -eq 'locked')
        if ($closed -eq 'halted') { Send-Progress 'stopped' 0 0 'halted' }
        $script:Told = 'told ' + $closed + $admin
        $comeback = Join-Path $GpuDir 'COMEBACK'
        if (-not $working -and (Test-Path -LiteralPath $comeback)) {
            Remove-Quietly $comeback            # it was on when an upgrade turned it off; the test decides, as always
            if ($closed -eq '' -and -not (Test-On)) { Start-Work '' 'upgrade' 'on' ''; $working = $true }
        }
    }
    if ($admin -and (Test-On)) { Set-GpuOff 'lock'; Send-Progress 'stopped' 0 0 'locked' }
    # Work can take longer than the service waits for a sign of this helper.
    if (-not $working) { Watch-Gpu } elseif (Test-On) { [void](Invoke-GpuTool $GpuAccount @('alive')) }
    if (-not (Send-Beside)) { Wait-AfterLoss; return $true }
    $script:Fails = 0
    if ($closed -eq 'locked' -and -not $working -and -not (Test-On)) {
        Start-Sleep -Seconds 10                 # locked and off: nothing the grid asks reaches this PC
        return $true
    }
    $dropping = Join-Path $RunDir 'dropping'
    if (Test-Path -LiteralPath $dropping) {
        Write-GpuNote 'vm.silence' 'Too many answers did not fit their form. Nothing is taken for 10 minutes.'
        Remove-Quietly $dropping
        if (Test-On) { Set-GpuOff 'link' }
        Start-Sleep -Seconds 600
        return $true
    }
    $wait = '50'
    if (Test-Runs 'work') { $wait = '3' }
    $began = [DateTime]::UtcNow
    $answer = Invoke-Grid @('gpu-request', 'wait', $wait) $null 75
    # A PC that slept: what was asked before that is not fresh any more.
    if (([DateTime]::UtcNow - $began).TotalSeconds -gt 120) { New-Nonce; $script:OfferPrevious = @(); return $true }
    if ($answer.Dropped) { Start-Sleep -Seconds 1; return $true }
    if (-not $answer.Ok) { Wait-AfterLoss; return $true }
    $line = $null
    try { $line = Get-Field ($answer.Text | ConvertFrom-Json) 'request' $null } catch { }
    if ($line -is [string]) { Receive-Request $line } else { Write-Dropped ([Text.Encoding]::ASCII.GetBytes($answer.Text)) }
    return $true
}

function Invoke-Helper {
    $single = Enter-Single 'gpu-helper'
    if ($null -eq $single) { return }
    try {
        Initialize-GpuFolders
        Save-Process 'helper' (Get-Process -Id $PID)
        # Left by a helper that was ended: without one nobody watched, so nothing stays on.
        if ((Test-Runs 'service') -or (Test-Path -LiteralPath (Get-LinkedMark))) { Set-GpuOff 'ended' ([bool](Test-Path -LiteralPath (Join-Path $GpuDir 'COMEBACK'))) }
        while (Invoke-Round) { }
    }
    finally {
        if (Test-On) { Set-GpuOff 'ended' }
        Remove-Quietly (Join-Path $RunDir 'helper.pid')
        $single.ReleaseMutex()
    }
}

# Before Cybertron stops, is upgraded or is removed: nothing of this is left
# running. With -KeepJobs (an upgrade) the next helper turns it on again.
function Stop-AllForGood([string]$Actor, [bool]$Keep) {
    if (-not (Test-Path -LiteralPath $GpuDir)) { return }
    $on = Test-On
    Stop-Saved 'helper'
    Set-GpuOff $Actor $Keep
    if ($Keep -and $on) { Write-Text (Join-Path $GpuDir 'COMEBACK') '1' }
}

# -RemoveData: only after the person asked for it (Install-Cybertron.ps1
# -Uninstall -RemoveDistro), and only what this script made.
function Uninstall-Gpu([bool]$Data) {
    Stop-AllForGood 'uninstall' $false
    if (-not $Data) {
        if (Test-GpuDistro) { Write-Host '    The Linux part of Use GPU is kept, with its models and results. To delete it too: -Uninstall -RemoveDistro' }
        return $true
    }
    if (-not (Remove-GpuDistro)) { Write-Warning 'The Linux part of Use GPU could not be removed.'; return $false }
    foreach ($folder in @($RunDir, $CountDir, $DownloadDir, $DistroDir, $GpuDir)) {
        if (-not (Test-Path -LiteralPath $folder)) { continue }
        foreach ($file in @(Get-ChildItem -LiteralPath $folder -Force | Where-Object { -not $_.PSIsContainer })) { Remove-Quietly $file.FullName }
        if (@(Get-ChildItem -LiteralPath $folder -Force).Count -eq 0) { Remove-Quietly $folder }
    }
    return $true
}

function Show-Status {
    $pc = Get-ThisPc
    $state = 'off'
    if (Test-On) { $state = 'on' }
    if ((Get-Closed) -ne '') { $state += ' (' + (Get-Closed) + ')' }
    Write-Host 'Use GPU (Preview)'
    Write-Host ('  Graphics card:  ' + (Get-PlainText $pc.name))
    if ($pc.verdict.text -ne '') { Write-Host ('  ' + $pc.verdict.text) }
    Write-Host ('  State:          ' + $state)
    $helper = 'not running (it starts with Cybertron)'
    if (Test-Runs 'helper') { $helper = 'running (the switch in Settings works)' }
    Write-Host ('  Helper:         ' + $helper)
}

function Read-GridDistro {
    try { $config = [IO.File]::ReadAllText($ConfigPath) | ConvertFrom-Json } catch { return '' }
    $name = [string](Get-Field $config 'distro' 'Cybertron')
    if ([string](Get-Field $config 'mode' 'wsl') -ne 'wsl' -or -not (Test-Form $name '[A-Za-z0-9._-]+')) { return '' }
    return $name
}

# Dot-sourcing (". .\Cybertron-Gpu.ps1") only loads the functions (tests).
if ($MyInvocation.InvocationName -eq '.') { return }

# Without a byte order mark: .NET would send it in front of everything that goes
# into a distribution. There may be no console (hidden window).
try { [Console]::InputEncoding = New-Object Text.UTF8Encoding($false) } catch { }
try { [Console]::OutputEncoding = New-Object Text.UTF8Encoding($false) } catch { }

$exitCode = 0
try {
    $found = Read-GridDistro
    if ($found -ne '') { $GridDistro = $found }
    elseif (@('helper', 'work', 'relay') -contains $Mode) { exit 0 }      # a virtual machine elsewhere: not for this PC
    $script:Request = $RequestId
    if (@('helper', 'work', 'relay', 'end', 'uninstall') -notcontains $Mode) { $script:Actor = 'terminal'; Initialize-GpuFolders }
    switch ($Mode) {
        'helper' { Invoke-Helper }
        'work' { Invoke-Work $Verb $Argument }
        'relay' { Invoke-Relay }
        'status' { Show-Status }
        'off' { Set-GpuOff 'terminal'; Write-GpuNote 'switch.off' 'Use GPU was turned off.'; Write-Host 'Use GPU is off.' }
        'stop-all' { Set-GpuHalt; Write-Host 'Everything was stopped. Nothing starts again until you allow it in Settings.' }
        'clear' { Clear-Halt; Write-Host 'Use GPU can be turned on again.' }
        'lock' {
            Write-Text (Join-Path $GpuDir 'LOCK') '1'
            Write-GpuNote 'lock' 'Use GPU was locked.'
            Set-GpuOff 'lock'
            Write-Host 'Locked. Settings shows no switch, and this PC takes no request to turn it on.'
        }
        'unlock' {
            if (Test-AdminLock) { throw 'An administrator of this PC locked Use GPU and has to unlock it.' }
            Remove-Quietly (Join-Path $GpuDir 'LOCK')
            Write-GpuNote 'unlock' 'Use GPU was unlocked.'
            Write-Host 'Unlocked.'
        }
        'end' {
            $actor = 'stop'
            if ($KeepJobs) { $actor = 'upgrade' }
            Stop-AllForGood $actor ([bool]$KeepJobs)
        }
        'uninstall' { if (-not (Uninstall-Gpu ([bool]$RemoveData))) { $exitCode = 1 } }
    }
}
catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    $exitCode = 1
}
exit $exitCode
