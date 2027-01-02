<#
.SYNOPSIS
    Self-test for Cybertron-Gpu.ps1, the Windows side of "Use GPU".
    Needs no WSL and no graphics card. Writes only below %TEMP%:

        powershell -NoProfile -ExecutionPolicy Bypass -File .\windows\tests\Test-CybertronGpu.ps1

    Exit code 0 = all checks passed.
#>
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$gpuPath = Join-Path (Split-Path -Parent $here) 'Cybertron-Gpu.ps1'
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

$oldLocal = $env:LOCALAPPDATA
$testRoot = Join-Path ([IO.Path]::GetTempPath()) ('cybertron-gpu-test-' + [Guid]::NewGuid().ToString('N'))
[void](New-Item -ItemType Directory -Path $testRoot)
$env:LOCALAPPDATA = $testRoot
try {
    . $gpuPath
    Check 'dot-sourcing starts nothing' @((Test-Path Function:\Invoke-Helper), (Test-Path -LiteralPath $GpuDir)) @($true, $false)
    Initialize-GpuFolders

    # --- forms ---------------------------------------------------------------
    Check 'form: whole text' (Test-Form 'abc' '[a-z]+') $true
    Check 'form: no line end' (Test-Form "abc`n" '[a-z]+') $false
    Check 'form: case counts' (Test-Form 'ABC' '[a-z]+') $false
    Check 'form: alternatives stay inside' (Test-Form 'abX' 'ab|cd') $false
    Check 'hex' @((Test-Hex ('a' * 64) 64), (Test-Hex ('A' * 64) 64), (Test-Hex ('a' * 63) 64)) @($true, $false, $false)
    Check 'plain text' (Get-PlainText ('NVIDIA <b>"RTX"</b> & 4070')) 'NVIDIA bRTXb  4070'
    Check 'plain text is cut' (Get-PlainText ('x' * 200)).Length 80

    $id = '0123456789abcdef'
    $nonce = '0123456789abcdef' * 2
    $digest = 'ab' * 32
    foreach ($line in @("off $id", "test $id $nonce", "remove-install $id $nonce", "clear-halt $id $nonce", "on $id $nonce $digest",
            "converter-add $id $nonce $digest", "host-update $id $nonce $digest", "model-add $id $nonce small-4b", "model-remove $id $nonce small-4b")) {
        $request = ConvertFrom-Request $line
        Check "request: $line" ($null -ne $request -and $request.verb -ceq $line.Split(' ')[0] -and $request.id -ceq $id) $true
    }
    foreach ($line in @('', 'off', "OFF $id", "off $id ", " off $id", "off $id`n", "off $id $nonce", "on $id $nonce", "on $id $digest $nonce", "test $id $nonce x",
            "model-add $id $nonce ../x", "model-add $id $nonce -x", "model-add $id $nonce A", "model-add $id $nonce a;b", "model-add $id $nonce `$(calc)", "run $id $nonce", ('off ' + ('a' * 300)))) {
        Check "no request: $line" ($null -eq (ConvertFrom-Request $line)) $true
    }

    # --- what this PC is -----------------------------------------------------
    $cards = @(ConvertFrom-GpuQuery "0, NVIDIA GeForce RTX 4070, 12282, 300, 551.23`r`n1, NVIDIA GeForce RTX 4070 Ti SUPER, 16376, 1024, 551.23`n")
    Check 'nvidia-smi: two cards' $cards.Count 2
    Check 'nvidia-smi: the larger one' @((Get-BestCard $cards).name, (Get-BestCard $cards).memoryGb, (Get-BestCard $cards).usedMb) @('NVIDIA GeForce RTX 4070 Ti SUPER', 16, 1024)
    Check 'nvidia-smi: no driver' @(ConvertFrom-GpuQuery "NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver.").Count 0
    $unknown = @(ConvertFrom-GpuQuery '0, NVIDIA X, 16376, [N/A], [N/A]')
    Check 'nvidia-smi: unknown values' @($unknown.Count, $unknown[0].usedMb, $unknown[0].driver) @(1, 0, '')
    Check 'nvidia-smi: one field too many' @(ConvertFrom-GpuQuery '0, NVIDIA, X, 16376, 1, 551.23').Count 0

    # Made-up minimums: the real list has none yet.
    $ready = '{ "format": 1, "released": true, "min_driver": "500.10", "min_wsl": "2.0.0" }' | ConvertFrom-Json
    $empty = '{ "format": 1, "released": false, "min_driver": "", "min_wsl": "" }' | ConvertFrom-Json
    $open = '{ "format": 1, "released": true, "min_driver": "", "min_wsl": "" }' | ConvertFrom-Json
    $large = @($cards[1])
    $old = @(@{ index = 0; name = 'NVIDIA X'; memoryGb = 16; usedMb = 0; driver = '499.99' })
    $cases = @(
        @('ready', $large, @(), '2.1.5', $ready, 'ready', 'windows-cuda-wsl', 'ready'),
        @('list not released', $large, @(), '2.1.5', $empty, 'not-yet', 'windows-cuda-wsl', 'not-yet'),
        @('list without minimums', $large, @(), '2.1.5', $open, 'not-yet', 'windows-cuda-wsl', 'not-yet'),
        @('no list', $large, @(), '2.1.5', $null, 'not-yet', 'windows-cuda-wsl', 'not-yet'),
        @('small card', @($cards[0]), @(), '2.1.5', $ready, 'too-little-memory', 'windows-cuda-wsl', 'memory'),
        @('old driver', $old, @(), '2.1.5', $ready, 'no-driver', 'windows-cuda-wsl', 'driver'),
        @('old WSL', $large, @(), '1.9.9', $ready, 'old-system', 'windows-cuda-wsl', 'system'),
        @('WSL of no known version', $large, @(), '', $ready, 'old-system', 'windows-cuda-wsl', 'system'),
        @('NVIDIA without its driver', @(), @('NVIDIA GeForce RTX 4070'), '2.1.5', $ready, 'no-driver', 'windows-cuda-wsl', 'driver'),
        @('AMD RX 7900', @(), @('AMD Radeon RX 7900 XTX'), '2.1.5', $ready, 'not-yet', 'windows-rocm', 'amd-preview'),
        @('AMD RX 9070', @(), @('AMD Radeon RX 9070 XT'), '2.1.5', $ready, 'not-yet', 'windows-rocm', 'amd-preview'),
        @('AMD RX 6800', @(), @('AMD Radeon RX 6800'), '2.1.5', $ready, 'wrong-gpu', 'none', 'cannot'),
        @('Intel Arc', @(), @('Intel(R) Arc(TM) A770 Graphics'), '2.1.5', $ready, 'wrong-gpu', 'none', 'intel-experimental'),
        @('Intel UHD', @(), @('Intel(R) UHD Graphics 770'), '2.1.5', $ready, 'wrong-gpu', 'none', 'cannot'),
        @('nothing', @(), @('Microsoft Basic Display Adapter'), '2.1.5', $ready, 'no-gpu', 'none', 'nothing'))
    foreach ($case in $cases) {
        $verdict = Get-Verdict $case[1] $case[2] $case[3] $case[4]
        Check ('this PC: ' + $case[0]) @($verdict.situation, $verdict.backend, $verdict.text) @($case[5], $case[6], $Texts[$case[7]])
    }

    Check 'card: the one the verdict is about' (Get-CardName @('Intel(R) UHD Graphics 770', 'AMD Radeon RX 7900 XTX')) 'AMD Radeon RX 7900 XTX'
    Check 'card: Arc beside other Intel graphics' (Get-CardName @('Intel(R) UHD Graphics 770', 'Intel(R) Arc(TM) A770 Graphics')) 'Intel(R) Arc(TM) A770 Graphics'
    Check 'card: NVIDIA without its driver' (Get-CardName @('Intel(R) UHD Graphics 770', 'NVIDIA GeForce RTX 4070')) 'NVIDIA GeForce RTX 4070'
    Check 'card: none' @((Get-CardName @('Microsoft Basic Display Adapter')), (Get-CardName @())) @('', '')

    # --- small things --------------------------------------------------------
    Check 'count: two are allowed' @((Test-Count 'x' 2 3600), (Test-Count 'x' 2 3600), (Test-Count 'x' 2 3600)) @($true, $true, $false)
    Write-Text (Join-Path $CountDir 'y') "1`nrubbish`n99999999999999"
    Check 'count: old and odd lines do not count' (Test-Count 'y' 1 3600) $true
    New-Nonce
    $first = Read-Text (Join-Path $RunDir 'nonce')
    New-Nonce
    Check 'nonce' @((Test-Hex $first 32), ($first -cne (Read-Text (Join-Path $RunDir 'nonce')))) @($true, $true)
    Check 'same folder' @((Test-SameFolder '\\?\C:\A\b\' 'c:\a\B'), (Test-SameFolder 'C:\a' 'C:\ab'), (Test-SameFolder '' '')) @($true, $false, $false)

    Save-Process 'me' (Get-Process -Id $PID)
    Check 'process: itself' (Test-Runs 'me') $true
    Write-Text (Join-Path $RunDir 'me.pid') ([string]$PID + ' 1')
    Check 'process: same number, other start' (Test-Runs 'me') $false

    $single = Enter-Single 'gpu-test'
    $ask = "& { . '" + $gpuPath.Replace("'", "''") + "'; if (`$null -eq (Enter-Single 'gpu-test')) { 'held' } else { 'free' } }"
    Check 'single: another process is kept out' ([string](& powershell.exe -NoProfile -ExecutionPolicy Bypass -Command $ask)) 'held'
    $single.ReleaseMutex()
    $single.Dispose()
    Check 'single: free again' ([string](& powershell.exe -NoProfile -ExecutionPolicy Bypass -Command $ask)) 'free'

    # --- calls with a limit --------------------------------------------------
    $cmd = Join-Path $env:SystemRoot 'System32\cmd.exe'
    $sort = Join-Path $env:SystemRoot 'System32\sort.exe'
    $ping = Join-Path $env:SystemRoot 'System32\ping.exe'
    $answer = Get-Answer (Invoke-Bounded $sort @() ([Text.Encoding]::ASCII.GetBytes("b`r`na`r`n")) 20 4096)
    Check 'call: input arrives unchanged' @($answer.Ok, $answer.Text) @($true, "a`r`nb")
    Check 'call: exit code' (Invoke-Bounded $cmd @('/d', '/c', 'exit', '3') $null 20 4096).Code 3
    Check 'call: too much output' (Invoke-Bounded $cmd @('/d', '/c', 'set') $null 20 10).Cut $true
    $began = [DateTime]::UtcNow
    Check 'call: too slow' (Invoke-Bounded $ping @('-n', '20', '127.0.0.1') $null 1 100000).Cut $true
    Check 'call: is ended then' (([DateTime]::UtcNow - $began).TotalSeconds -lt 10) $true
    Check-Throws 'call: an argument that needs quoting' { Invoke-Bounded $cmd @('/c', 'a&b') $null 5 10 } '*unexpected form*'
    $odd = New-Object PSObject -Property @{ Code = 0; Bytes = [byte[]](65, 7, 66); Cut = $false }
    $answer = Get-Answer $odd
    Check 'answer: control characters are dropped' @($answer.Ok, $answer.Dropped, $answer.Text) @($false, $true, '')

    # --- the link's two streams ----------------------------------------------
    $data = New-Object byte[] 200000
    (New-Object Random 7).NextBytes($data)
    $silent = New-Object IO.Pipes.AnonymousPipeServerStream([IO.Pipes.PipeDirection]::Out)
    $silentEnd = New-Object IO.Pipes.AnonymousPipeClientStream([IO.Pipes.PipeDirection]::In, $silent.ClientSafePipeHandle)
    $target = New-Object IO.MemoryStream
    Join-Streams @((New-Object IO.MemoryStream(, $data)), $silentEnd) @($target, (New-Object IO.MemoryStream)) { $true }
    Check 'streams: every byte, until one ends' @($target.Length, (Get-Sha256Text $target.ToArray())) @(200000, (Get-Sha256Text $data))
    $silent.Dispose()

    $silent = New-Object IO.Pipes.AnonymousPipeServerStream([IO.Pipes.PipeDirection]::Out)
    $silentEnd = New-Object IO.Pipes.AnonymousPipeClientStream([IO.Pipes.PipeDirection]::In, $silent.ClientSafePipeHandle)
    $other = New-Object IO.Pipes.AnonymousPipeServerStream([IO.Pipes.PipeDirection]::Out)
    $otherEnd = New-Object IO.Pipes.AnonymousPipeClientStream([IO.Pipes.PipeDirection]::In, $other.ClientSafePipeHandle)
    $silent.Write([byte[]](1, 2, 3), 0, 3)
    $target = New-Object IO.MemoryStream
    Join-Streams @($silentEnd, $otherEnd) @($target, (New-Object IO.MemoryStream)) { $false }
    Check 'streams: a small block goes on at once, and it ends without the helper' $target.Length 3
    $silent.Dispose()
    $other.Dispose()

    # --- from here on with stand-ins for WSL and the work --------------------
    $script:Folder = ''
    $script:WslCalls = @()
    function Get-DistroFolder([string]$Name) { return $script:Folder }
    function Invoke-Wsl([string[]]$Arguments) {
        $script:WslCalls += ($Arguments -join ' ')
        return New-Object PSObject -Property @{ Code = 0; Lines = @() }
    }
    $script:GridRuns = $true
    $script:GridCalls = @()
    $script:Sent = @{}
    $script:Next = ''
    $script:LinkText = '{"on": false, "sudo_programs": []}'
    $script:LockText = '{"ok": true, "locks": {"web-updates": false, "gpu": false, "sudo": false}}'
    $script:Phases = @()
    function Test-GridRuns { return $script:GridRuns }
    function Invoke-Grid([string[]]$Words, $InputBytes = $null, [int]$Seconds = 30) {
        $script:GridCalls += ($Words -join ' ')
        $text = ''
        if ($Words[0] -eq 'gpu-host-state') { $script:Sent[$Words[1]] = [Text.Encoding]::ASCII.GetString($InputBytes) }
        if ($Words[0] -eq 'gpu-host-state' -and $Words[1] -eq 'progress') { $script:Phases += ($script:Sent['progress'] | ConvertFrom-Json).phase }
        if ($Words[0] -eq 'feature-lock') { $text = $script:LockText }
        if ($Words[0] -eq 'gpu-link') { $text = $script:LinkText }
        if ($Words[0] -eq 'gpu-request') { $text = (@{ request = $script:Next } | ConvertTo-Json -Compress); $script:Next = '' }
        return New-Object PSObject -Property @{ Ok = $true; Dropped = $false; Text = $text }
    }
    $script:Pc = @{ verdict = (Get-Verdict $large @() '2.1.5' $empty); name = 'NVIDIA GeForce RTX 4070 Ti SUPER'; memoryGb = 16; table = $empty }
    $script:Works = @()
    $script:Offs = @()
    $script:IsOn = $false
    $script:AdminLocked = $false
    $script:Running = @()
    function Get-ThisPc { return $script:Pc }
    function Get-NvidiaCards { return $large }
    function Start-Work([string]$Id, [string]$Actor, [string]$What, [string]$Word) { $script:Works += ("$Actor $What $Word").Trim() }
    $realOff = ${function:Set-GpuOff}
    function Set-GpuOff([string]$Actor, [bool]$Keep = $false) { $script:Offs += $Actor; $script:IsOn = $false; Remove-Quietly (Get-LinkedMark) }
    function Test-On { return $script:IsOn }
    function Test-AdminLock { return $script:AdminLocked }
    function Test-Runs([string]$Name) { return ($script:Running -contains $Name) }
    function Invoke-GpuTool([string]$User, [string[]]$Words, $InputBytes = $null, [int]$Seconds = 60) { return New-Object PSObject -Property @{ Ok = $true; Dropped = $false; Text = '' } }
    function Get-ServiceFacts { return @{ STATE = 'on' } }
    function Start-Sleep { }
    function Show-Notice([string]$Key) { }
    function Get-SentProgress { return ($script:Sent['progress'] | ConvertFrom-Json) }
    function Clear-Calls { $script:GridCalls = @(); $script:Works = @(); $script:Offs = @(); $script:Sent.Remove('progress') }

    # only our own distribution
    $script:Folder = 'C:\Users\x\other'
    Check 'distribution: a foreign one of that name stays' @((Remove-GpuDistro), $script:WslCalls.Count) @($true, 0)
    Check 'distribution: nothing is made beside it' @((Install-GpuDistro 'C:\x.tar' 'x'), $script:WslCalls.Count) @($false, 0)
    $script:Folder = '\\?\' + $DistroDir
    Check 'distribution: ours is removed' (Remove-GpuDistro) $true
    Check 'distribution: by its name' $script:WslCalls @('--terminate Cybertron-GPU', '--unregister Cybertron-GPU')
    $script:Folder = ''
    Check 'install: nothing from a list that is not released' (Install-List $empty 'install') $false

    # the offer
    Clear-Calls
    Check 'round: goes on' (Invoke-Round) $true
    $offer = $script:Sent['offer'] | ConvertFrom-Json
    Check 'offer: not yet, only off' @($offer.situation, $offer.backend, $offer.released, (@($offer.verbs) -join ',')) @('not-yet', 'windows-cuda-wsl', $false, 'off')
    Check 'offer: lists are lists' ([bool]($script:Sent['offer'].Contains('"models":[]') -and $script:Sent['offer'].Contains('"install":[]') -and $script:Sent['offer'].Contains('"verbs":["off"]'))) $true
    Check 'offer: card' @($offer.device.name, $offer.device.memory_gb) @('NVIDIA GeForce RTX 4070 Ti SUPER', 16)
    Check 'offer: the file has the same bytes' ([IO.File]::ReadAllText((Join-Path $RunDir 'offer.json'))) $script:Sent['offer']
    Check 'round: a lock that is not ours is left alone, then a request is asked for' @((@($script:GridCalls) -contains 'feature-lock gpu off'), $script:GridCalls[-1]) @($false, 'gpu-request wait 50')
    Check 'beside: not ended' ($script:Sent['beside'] | ConvertFrom-Json).ended ''
    Check 'beside: nonce' ($script:Sent['beside'] | ConvertFrom-Json).nonce (Read-Text (Join-Path $RunDir 'nonce'))
    Clear-Calls
    [void](Invoke-Round)
    Check 'offer: only once' (@($script:GridCalls) -contains 'gpu-host-state offer') $false

    # the service hears of the helper also during a long download
    $plainTool = ${function:Invoke-GpuTool}
    $script:ToolCalls = @()
    function Invoke-GpuTool([string]$User, [string[]]$Words, $InputBytes = $null, [int]$Seconds = 60) { $script:ToolCalls += ($Words -join ' '); return New-Object PSObject -Property @{ Ok = $true; Dropped = $false; Text = '' } }
    $script:IsOn = $true
    $script:Running = @('work', 'service')
    [void](Invoke-Round)
    Check 'alive: during work' ($script:ToolCalls -contains 'alive') $true
    $script:IsOn = $false
    $script:Running = @()
    ${function:Invoke-GpuTool} = $plainTool

    # requests
    function Send-Line([string]$Line) { Clear-Calls; $script:Next = $Line; [void](Invoke-Round) }
    $now = Read-Text (Join-Path $RunDir 'nonce')
    $right = Get-FileSha256 (Join-Path $RunDir 'offer.json')
    Send-Line "on $id $now $digest"
    Check 'on: another offer' @((Get-SentProgress).failure, $script:Works.Count) @('changed', 0)
    Check 'on: the nonce is used up' ((Read-Text (Join-Path $RunDir 'nonce')) -cne $now) $true
    [void](Invoke-Round)                        # publishes the offer again
    Send-Line "on $id $now $right"
    Check 'on: old nonce' @((Get-SentProgress).failure, $script:Works.Count) @('changed', 0)
    Send-Line ("on $id " + (Read-Text (Join-Path $RunDir 'nonce')) + " $right")
    Check 'on: taken' $script:Works @("page on $right")
    Send-Line "off $id"
    Check 'off: without a nonce' @(($script:Offs -join ','), (Get-SentProgress).phase, (Get-SentProgress).request) @('page', 'stopped', $id)
    Send-Line "on $id $now $right; calc"
    Check 'odd line: nothing' @($script:Works.Count, $script:Offs.Count) @(0, 0)

    # A request sent as soon as a worker ended keeps the unused nonce.
    $raceInstalledBefore = ${function:Test-Installed}
    $script:RaceInstalled = $false
    function Test-Installed($Table, [string]$List) { return ($List -eq 'install' -and $script:RaceInstalled) }
    function Finish-RaceWork { Write-Text (Join-Path $RunDir 'work.pid') 'finished'; $script:Running = @() }
    Finish-RaceWork
    [void](Invoke-Round)
    $raceBefore = Get-FileSha256 (Join-Path $RunDir 'offer.json')
    $raceNonce = Read-Text (Join-Path $RunDir 'nonce')
    $script:RaceInstalled = $true
    Finish-RaceWork
    Send-Line "on $id $raceNonce $raceBefore"
    Check 'after work: the offer is published again' ([bool]($script:Sent.ContainsKey('offer') -and ($script:Sent['offer'] | ConvertFrom-Json).installed)) $true
    Check 'after work: the next request is taken' $script:Works @("page on $raceBefore")
    Send-Line "test $id $raceNonce"
    Check 'after work: a used nonce is still refused' @((Get-SentProgress).failure, $script:Works.Count) @('changed', 0)

    # Only the files behind the lists change: an earlier offer is no longer good.
    $raceManifest = Join-Path (Join-Path $ShareDir 'hostgpu') 'gpu-models.json'
    [void](New-Item -ItemType Directory -Path (Split-Path -Parent $raceManifest) -Force)
    $raceHadManifest = Test-Path -LiteralPath $raceManifest -PathType Leaf
    $raceManifestBefore = ''
    if ($raceHadManifest) { $raceManifestBefore = [IO.File]::ReadAllText($raceManifest) }
    $raceNow = Get-FileSha256 (Join-Path $RunDir 'offer.json')
    $script:RaceInstalled = $false
    Finish-RaceWork
    [void](Invoke-Round)
    Check 'after work: an earlier equivalent offer' (Test-OfferAgreed $raceNow) $true
    Write-Text $raceManifest '{"format":1,"models":[],"changed":true}'
    Send-Line ("converter-add $id " + (Read-Text (Join-Path $RunDir 'nonce')) + " $raceNow")
    Check 'after work: changed files refuse an earlier offer' @((Get-SentProgress).failure, $script:Works.Count) @('changed', 0)
    if ($raceHadManifest) { Write-Text $raceManifest $raceManifestBefore } else { Remove-Quietly $raceManifest }
    [void](Invoke-Round)

    # What is shown changes: the earlier offer is refused.
    $raceNow = Get-FileSha256 (Join-Path $RunDir 'offer.json')
    $raceMemory = $script:Pc.memoryGb
    $script:Pc.memoryGb = 32
    Finish-RaceWork
    Send-Line ("on $id " + (Read-Text (Join-Path $RunDir 'nonce')) + " $raceNow")
    Check 'after work: a changed offer is refused' @((Get-SentProgress).failure, $script:Works.Count) @('changed', 0)
    $script:Pc.memoryGb = $raceMemory
    [void](Invoke-Round)

    # Locking and unlocking also ends the use of earlier offers.
    $raceNow = Get-FileSha256 (Join-Path $RunDir 'offer.json')
    $script:RaceInstalled = $true
    Finish-RaceWork
    [void](Invoke-Round)
    $raceNonce = Read-Text (Join-Path $RunDir 'nonce')
    $script:AdminLocked = $true
    Finish-RaceWork
    [void](Invoke-Round)
    Check 'after work: a lock renews the nonce' ((Read-Text (Join-Path $RunDir 'nonce')) -cne $raceNonce) $true
    Check 'after work: a lock forgets earlier offers' @($script:OfferPrevious).Count 0
    $script:AdminLocked = $false
    ${function:Test-Installed} = $raceInstalledBefore
    [void](Invoke-Round)
    [void](Invoke-Round)
    Clear-Calls

    # stop everything
    Write-Text (Join-Path $GpuDir 'HALT') '1'
    Send-Line ''
    Check 'halted: offer' @(($script:Sent['offer'] | ConvertFrom-Json).situation, (Get-SentProgress).failure) @('halted', 'halted')
    $right = Get-FileSha256 (Join-Path $RunDir 'offer.json')
    Send-Line ("on $id " + (Read-Text (Join-Path $RunDir 'nonce')) + " $right")
    Check 'halted: not on' @((Get-SentProgress).failure, $script:Works.Count) @('halted', 0)
    Send-Line ("clear-halt $id " + (Read-Text (Join-Path $RunDir 'nonce')))
    Check 'halted: may be cleared' $script:Works @('page clear-halt')
    Remove-Quietly (Join-Path $GpuDir 'HALT')

    # locked
    $script:AdminLocked = $true
    $script:IsOn = $true
    Send-Line ''
    Check 'admin lock: ends it' $script:Offs @('lock')
    Check 'admin lock: also among the programs' (@($script:GridCalls) -contains 'feature-lock gpu on') $true
    Check 'admin lock: offer' ($script:Sent['offer'] | ConvertFrom-Json).situation 'locked'
    Send-Line "on $id $now $right"
    Check 'locked: no request is asked for' (@($script:GridCalls | Where-Object { $_ -like 'gpu-request*' }).Count) 0
    Check 'locked: told' (Get-Closed) 'locked'
    $script:AdminLocked = $false
    $script:Next = ''
    Send-Line ''
    Check 'unlocked: our own lock is taken back' (@($script:GridCalls) -contains 'feature-lock gpu off') $true
    Send-Line ''
    Check 'unlocked: only once' (@($script:GridCalls) -contains 'feature-lock gpu off') $false
    foreach ($text in @('{"ok": true, "locks": {"gpu": true}}', '{"ok": true}', 'odd')) {
        $script:LockText = $text
        $script:AdminLocked = $true
        Send-Line ''
        $calls = @($script:GridCalls)
        $script:AdminLocked = $false
        Send-Line ''
        $calls += @($script:GridCalls)
        Check "a lock somebody else has set stays: $text" @(($calls -contains 'feature-lock gpu on'), ($calls -contains 'feature-lock gpu off')) @($false, $false)
    }

    # while it is on
    $script:IsOn = $true
    $script:Running = @('service', 'relay')
    Write-Text (Get-LinkedMark) '1'
    $script:LinkText = '{"on": true, "sudo_programs": []}'
    Clear-Calls
    Watch-Gpu
    Check 'watch: all is well' @($script:Offs.Count, $script:Works.Count) @(0, 0)
    $script:Running = @('service')
    Watch-Gpu
    Check 'watch: the relay is gone' $script:Works @('link relink')
    $script:LinkText = '{"on": true, "sudo_programs": ["builder", "<x>"]}'
    Watch-Gpu
    Check 'watch: a program with sudo ends it' @(($script:Offs -join ','), (Get-SentProgress).failure, (Get-SentProgress).detail) @('sudo', 'sudo', 'builder, a program')
    $script:LinkText = '{"on": "yes"}'
    Check 'link: an odd answer is none' ($null -eq (Get-Link)) $true
    $script:LinkText = '{"on": true, "sudo_programs": []}'

    # why it is off
    Check 'ended: sudo is neither' (Get-Ended) ''
    $script:Running = @()
    Write-Text (Get-LinkedMark) '1'
    Watch-Gpu
    Check 'ended: the service is gone' @((Get-Ended), (Get-SentProgress).phase, (Test-Path -LiteralPath (Get-LinkedMark))) @('failed', 'stopped', $false)
    [void](Send-Beside)
    Check 'ended: the server is told' ($script:Sent['beside'] | ConvertFrom-Json).ended 'failed'
    & $realOff 'page'
    Check 'ended: what Settings asked for needs no word' (Get-Ended) ''
    Check 'end-jobs: off ends kept jobs too' (Test-Path -LiteralPath (Get-EndJobsMark)) $true
    Remove-Quietly (Get-EndJobsMark)
    & $realOff 'link'
    Check 'ended: the connection was lost' (Get-Ended) 'failed'
    $script:Phases = @()
    & $realOff 'terminal'
    Check 'ended: turned off here' @((Get-Ended), ($script:Phases -join ',')) @('owner', 'stopped')
    Set-Ended 'ended'
    Check 'ended: the wish of the owner stays' (Get-Ended) 'owner'
    Write-Text (Join-Path $GpuDir 'ended') 'rubbish'
    Check 'ended: only the two words' (Get-Ended) ''
    foreach ($actor in @('stop-all', 'lock', 'stop')) {
        Remove-Quietly (Join-Path $GpuDir 'ended')
        & $realOff $actor
        Check "ended: $actor" (Get-Ended) 'owner'
    }
    Remove-Quietly (Join-Path $GpuDir 'ended')
    Remove-Quietly (Get-EndJobsMark)
    & $realOff 'upgrade' $true
    Check 'end-jobs: an upgrade keeps them' (Test-Path -LiteralPath (Get-EndJobsMark)) $false
    Check 'ended: an upgrade is no wish' (Get-Ended) ''
    Write-Text (Join-Path $GpuDir 'COMEBACK') '1'
    & $realOff 'ended' $true
    Check 'ended: it comes back by itself' (Get-Ended) ''
    Remove-Quietly (Join-Path $GpuDir 'COMEBACK')

    # the connection is made again
    $script:Connects = $true
    function Connect-Gpu([int]$Seconds) { if (-not $script:Connects) { Set-Failed 'connection' 'x' }; return $script:Connects }
    $script:OffMark = Get-OffMark
    $script:Failed = ''
    $script:Phases = @()
    Check 'relink: says starting, then done' @((Invoke-Relink), ($script:Phases -join ','), (Get-Ended)) @($true, 'starting,done', '')
    $script:Connects = $false
    $script:Phases = @()
    Check 'relink: failed' @((Invoke-Relink), ($script:Phases -join ','), (Get-Ended)) @($false, 'starting,failed', 'failed')
    $script:Failed = ''
    $script:Connects = $true

    # comeback after an upgrade
    $script:Running = @()
    $script:Told = ''
    Write-Text (Join-Path $GpuDir 'COMEBACK') '1'
    Send-Line ''
    Check 'upgrade: on again' @(($script:Works -join ','), (Test-Path -LiteralPath (Join-Path $GpuDir 'COMEBACK'))) @('upgrade on', $false)

    # Cybertron was stopped
    $script:GridRuns = $false
    Check 'stopped: looks twice, then ends' @((Invoke-Round), (Invoke-Round)) @($true, $false)

    # turning it on ends what was said about the last end
    $script:GridRuns = $true
    $script:Pc = @{ verdict = (Get-Verdict $large @() '2.1.5' $ready); name = 'NVIDIA GeForce RTX 4070 Ti SUPER'; memoryGb = 16; table = $ready }
    function Test-Installed($Table, [string]$List) { return $true }
    function Start-GpuService { return $true }
    function Invoke-GpuTest([string]$Word) { return $true }
    Write-Text (Join-Path $GpuDir 'ended') 'owner'
    $script:OffMark = Get-OffMark
    Check 'on: it is not ended any more' @((Invoke-TurnOn), (Get-Ended), ($script:Sent['beside'] | ConvertFrom-Json).ended) @($true, '', '')
    Write-Text (Join-Path $GpuDir 'ended') 'owner'
    $script:Connects = $false
    Check 'on: when it did not work, the last end counts again' @((Invoke-TurnOn), (Get-Ended)) @($false, 'owner')

    # removal
    $script:WslCalls = @()
    $script:Folder = $DistroDir
    Check 'uninstall: keeps the distribution' @((Uninstall-Gpu $false), $script:WslCalls.Count, (Test-Path -LiteralPath $GpuDir)) @($true, 0, $true)
    [void](New-Item -ItemType Directory -Path $DistroDir -Force)
    Check 'uninstall with data' @((Uninstall-Gpu $true), (Test-Path -LiteralPath $GpuDir)) @($true, $false)
    Check 'uninstall with data: our distribution' (@($script:WslCalls) -contains '--unregister Cybertron-GPU') $true
}
finally {
    $env:LOCALAPPDATA = $oldLocal
    Remove-Item -LiteralPath $testRoot -Recurse -Force -ErrorAction SilentlyContinue
}

if ($script:Failures -gt 0) { Write-Host "$($script:Failures) of $($script:Checks) checks failed." -ForegroundColor Red; exit 1 }
Write-Host "All $($script:Checks) checks passed." -ForegroundColor Green
exit 0
