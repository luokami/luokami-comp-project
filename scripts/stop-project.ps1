# Windows PowerShell 5.1 compatible. Only the current session and this checkout.
[CmdletBinding()]
param([switch]$DryRun)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot

function Get-ProjectSnapshot {
    $session = [System.Diagnostics.Process]::GetCurrentProcess().SessionId
    Get-CimInstance -ClassName Win32_Process -Filter "SessionId=$session" -Property Name,ProcessId,ParentProcessId,CommandLine,CreationDate
}

function Select-ProjectProcesses([object[]]$Processes, [string]$Root) {
    $path = [regex]::Escape($Root.TrimEnd('\'))
    $venv = $path + '\\\.venv\\Scripts\\pythonw?\.exe'
    $python = '(?:"[^"]*\\pythonw?\.exe"|[^\s"]*\\pythonw?\.exe|pythonw?(\.exe)?)'
    $flags = '(?:\s+-(?:B|u|X\s*utf8))*\s+'
    $server = '^\s*(?:"?' + $venv + '"?' + $flags + '"?(?:\.\\)?run\.py"?|' +
        $python + $flags + '"?' + $path + '\\run\.py"?)\s*$'
    $wrapper = '^\s*' + $python + $flags + '"?' + $path + '\\server\\browser_driver\.py"?\s+run-driver\s*$'
    $driverPath = $path + '\\\.venv\\Lib\\site-packages\\playwright\\driver\\'
    $node = '^\s*"?' + $driverPath + 'node\.exe"?\s+"?' + $driverPath + 'package\\cli\.js"?\s+run-driver\s*$'
    $profileArg = '(?:^|\s)"?--user-data-dir="?' + $path + '\\data\\' +
        '(?:chrome_profile(?:_feeds)?|edge_profile_(?:listings|associations|address_evidence))' +
        '(?:_w\d+|_p|_[dp]_(?:crexi|loopnet|cityfeet|commercialcafe|commercialsearch|officespace|cbre|cimls|nai)|_photo_w\d+|address_evidence)?(?:_aux)?"?(?=\s|$)'
    $background = '(?:^|\s)"?--window-position=-32000,-32000"?(?=\s|$)'
    $pipe = '(?:^|\s)"?--remote-debugging-pipe"?(?=\s|$)'
    $byId = @{}
    $owned = @{}
    foreach ($item in $Processes) { $byId[[int]$item.ProcessId] = $item }
    # Sort parents first. Never attach a stale child to a recycled parent PID.
    foreach ($item in ($Processes | Sort-Object CreationDate)) {
        $id = [int]$item.ProcessId
        $ppid = [int]$item.ParentProcessId
        $parent = $byId[$ppid]
        $liveParent = $parent -and $parent.CreationDate -le $item.CreationDate
        $owner = if ($liveParent) { $owned[$ppid] }
        $cmd = [string]$item.CommandLine
        $kind = $null
        if (-not $item.CreationDate -or -not $cmd) { continue }
        if ($item.Name -in 'python.exe','pythonw.exe') {
            if ($cmd -match $server) { $kind = 'Server' }
            elseif ($cmd -match $wrapper) { $kind = 'Wrapper' }
        } elseif ($item.Name -eq 'node.exe' -and $cmd -match '\srun-driver\s*$') {
            # A separate manual login may also run Playwright from this venv.
            if ($owner -in 'Server','Wrapper' -or (-not $liveParent -and $cmd -match $node)) {
                $kind = 'Driver'
            }
        } elseif ($item.Name -in 'chrome.exe','msedge.exe') {
            if ($cmd -match '--remote-debugging-port(?:\s|=)') { continue }
            if ($cmd -match '(?:^|\s)--type=') {
                if (($owner -in 'Browser','Child' -and $item.Name -eq $parent.Name) -or
                    (-not $liveParent -and $cmd -match $profileArg)) { $kind = 'Child' }
            } elseif ($cmd -match $pipe -and $cmd -match $background -and $cmd -match $profileArg) {
                $kind = 'Browser'
            }
        }
        if ($kind) {
            $owned[$id] = $kind
            [pscustomobject]@{ Id=$id; Kind=$kind; Name=$item.Name; Created=$item.CreationDate }
        }
    }
}

function Invoke-LocalTaskApi([string]$Path, [string]$Method = 'GET', [hashtable]$Body) {
    $req = [Net.WebRequest]::Create("http://127.0.0.1:8000/api/$Path")
    $req.Proxy = $null
    $req.AllowAutoRedirect = $false
    $req.Timeout = 2000
    $req.ReadWriteTimeout = 2000
    $req.Method = $Method
    if ($Body) {
        $data = [Text.Encoding]::UTF8.GetBytes(($Body | ConvertTo-Json -Compress))
        $req.ContentType = 'application/json; charset=utf-8'
        $req.ContentLength = $data.Length
        $stream = $req.GetRequestStream()
        try { $stream.Write($data, 0, $data.Length) } finally { $stream.Dispose() }
    } elseif ($Method -eq 'POST') { $req.ContentLength = 0 }
    $response = $req.GetResponse()
    try {
        $reader = [IO.StreamReader]::new($response.GetResponseStream())
        try { $reader.ReadToEnd() | ConvertFrom-Json } finally { $reader.Dispose() }
    } finally { $response.Dispose() }
}

function Request-ProjectStop($Servers) {
    $listener = Get-NetTCPConnection -State Listen -LocalAddress 127.0.0.1 -LocalPort 8000 -ErrorAction SilentlyContinue
    if (-not $listener -or $listener.OwningProcess -notin $Servers.Id) { return }
    $waitFor = @()
    foreach ($path in 'status','email-enrich/status','history/correct-addresses/status') {
        try {
            $job = Invoke-LocalTaskApi $path
            if ($path -eq 'status') {
                if ($job.task_running -and $job.task_id -match '^[0-9a-f]{8}$') {
                    $waitFor += $path
                    $null = Invoke-LocalTaskApi "tasks/$($job.task_id)/stop" 'POST'
                }
            } elseif ($job.running) {
                $waitFor += $path
                if ($path -eq 'email-enrich/status') {
                    $null = Invoke-LocalTaskApi 'email-enrich/stop' 'POST' @{job_id=$job.job_id}
                } else {
                    $null = Invoke-LocalTaskApi 'history/correct-addresses/stop' 'POST'
                }
            }
        } catch { Write-Warning "Could not request a graceful stop for $path." }
    }
    $clock = [Diagnostics.Stopwatch]::StartNew()
    while ($waitFor.Count -and $clock.Elapsed.TotalSeconds -lt 15) {
        Start-Sleep -Milliseconds 400
        $waitFor = @($waitFor | Where-Object {
            try {
                $status = Invoke-LocalTaskApi $_
                $status.task_running -or $status.running
            } catch { $true }
        })
    }
}

function Stop-ProjectMember($Member) {
    $process = Get-Process -Id $Member.Id -ErrorAction SilentlyContinue
    if (-not $process) { return }
    try {
        # Pin the process handle while checking the start time and terminating it.
        $null = $process.Handle
        if ($process.ProcessName + '.exe' -ne $Member.Name -or
            [Math]::Abs(($process.StartTime - $Member.Created).Ticks) -ge 10) { return }
        $process.Kill()
    } catch {
        if (-not $process.HasExited) { Write-Warning "Could not stop $($Member.Name) PID $($Member.Id)." }
    } finally { $process.Dispose() }
}

function Invoke-ProjectCleanup([switch]$Preview) {
    $targets = @(Select-ProjectProcesses @(Get-ProjectSnapshot) $projectRoot)
    if ($Preview) { $targets | Select-Object Id,Kind,Name; return }
    $servers = @($targets | Where-Object Kind -eq 'Server')
    if ($servers.Count) {
        try { Request-ProjectStop $servers } catch { Write-Warning "The local service did not finish its stop request." }
    }
    # Keep identities captured before parents exit, including children without a profile flag.
    $remaining = $targets
    for ($pass = 0; $pass -lt 3 -and $remaining.Count; $pass++) {
        foreach ($member in $remaining) { Stop-ProjectMember $member }
        Start-Sleep -Milliseconds 500
        $snapshot = @(Get-ProjectSnapshot)
        $current = @(Select-ProjectProcesses $snapshot $projectRoot)
        $newServer = @($current | Where-Object { $_.Kind -eq 'Server' -and $_.Id -notin $servers.Id })
        if ($newServer.Count) { throw 'Another project server started during shutdown. Cleanup stopped.' }
        $stillAlive = @{}
        foreach ($proc in $snapshot) { $stillAlive[[int]$proc.ProcessId] = $proc.CreationDate }
        $remaining = @($current)
        foreach ($member in $targets) {
            if ($stillAlive[$member.Id] -eq $member.Created -and $member.Id -notin $current.Id) {
                $remaining += $member
            }
        }
    }
    if ($remaining.Count) { throw "$($remaining.Count) project processes remain. Check permissions." }
    Write-Output "Project shutdown complete. No matching service or browser processes remain."
}

if ($MyInvocation.InvocationName -ne '.') {
    Invoke-ProjectCleanup -Preview:$DryRun
}
