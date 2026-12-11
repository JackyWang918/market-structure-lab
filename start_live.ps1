[CmdletBinding()]
param(
    [switch]$StatusOnly
)

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
$port = 8501
$pageUrl = "http://127.0.0.1:$port/"
$logDirectory = Join-Path $root 'data\live_runtime'

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Project Python is missing. Run 'uv sync --locked' from $root first."
}

function Get-MarketPageProcess {
    $owners = @(Get-NetTCPConnection -State Listen | Where-Object LocalPort -eq $port |
        Select-Object -ExpandProperty OwningProcess -Unique)
    if ($owners.Count -eq 0) {
        return
    }
    if ($owners.Count -ne 1) {
        throw "Port $port has multiple listeners. Existing processes were left unchanged."
    }

    $server = Get-CimInstance Win32_Process -Filter "ProcessId = $($owners[0])"
    $command = $server.CommandLine
    $combined = $command -match '(?i)(?:^|\s)-m\s+zec_replay\s+live(?:\s|$)'
    $viewer = $command -match '(?i)\bstreamlit(?:\.exe)?"?\s+run\s+"?(?:[^"]*[\\/])?app\.py(?:"|\s|$)'
    $projectCommand = [regex]::Escape("$root\")
    $ancestor = $server
    for ($depth = 0; $ancestor -and $depth -lt 5; $depth++) {
        if ($ancestor.ExecutablePath -match "^$projectCommand" -or $ancestor.CommandLine -match $projectCommand) {
            break
        }
        $ancestor = Get-CimInstance Win32_Process -Filter "ProcessId = $($ancestor.ParentProcessId)"
    }
    if ((-not $combined -and -not $viewer) -or -not $ancestor -or $depth -eq 5) {
        throw "Port $port is already occupied by an unrecognized process. It was left unchanged."
    }
    if ($command -match '(?i)(?:^|\s)--live-read-only(?:\s|$)') {
        Write-Warning "The existing page is read-only. The launcher will leave it unchanged."
    }
    [pscustomobject]@{
        Id = $server.ProcessId
        Started = $server.CreationDate
        Combined = $combined
        Orders = $command -match '(?i)(?:^|\s)--execute-orders(?:\s|$)'
    }
}

function Test-MarketPageHealth {
    try {
        $response = Invoke-WebRequest -UseBasicParsing -Uri "${pageUrl}_stcore/health" -TimeoutSec 2
        return ($response.StatusCode -eq 200 -and $response.Content.Trim() -eq 'ok')
    }
    catch {
        return $false
    }
}

function Test-HourlyMonitorRunning {
    $result = & $python -m zec_replay monitor --status
    if ($LASTEXITCODE -ne 0 -or $result -notin @('running', 'stopped')) {
        throw 'Could not check the hourly monitor status.'
    }
    return ($result -eq 'running')
}

function Start-MarketProcess {
    param([string]$Name, [string[]]$Arguments)

    $null = New-Item -ItemType Directory -Path $logDirectory -Force
    $prefix = Join-Path $logDirectory ("$Name-" + [guid]::NewGuid().ToString('N'))
    $process = Start-Process -FilePath $python -WorkingDirectory $root -ArgumentList $Arguments `
        -WindowStyle Hidden -PassThru -RedirectStandardOutput "$prefix.out.log" -RedirectStandardError "$prefix.err.log"
    [pscustomobject]@{ Process = $process; ErrorLog = "$prefix.err.log" }
}

Push-Location -LiteralPath $root
try {
    $page = Get-MarketPageProcess
    $running = Test-HourlyMonitorRunning
    $healthy = $null -ne $page -and (Test-MarketPageHealth)
    $legacyOrTrading = $page -and $page.Combined -and (
        $page.Orders -or $page.Started -lt (Get-Item -LiteralPath (Join-Path $root 'zec_replay\live.py')).LastWriteTime
    )

    if ($StatusOnly) {
        $pageStatus = if ($healthy) { "running (PID $($page.Id))" } elseif ($page) { 'unhealthy' } else { 'stopped' }
        $monitorStatus = if ($running) { 'running' } elseif ($legacyOrTrading) { 'unverified (existing live service)' } else { 'stopped' }
        Write-Host "Page is $pageStatus."
        Write-Host "Hourly monitor is $monitorStatus."
    }
    else {
        if ($page -and -not $healthy) {
            throw "The page is listening on $port but did not pass its health check. Existing processes were left unchanged."
        }
        if (-not $running -and $legacyOrTrading) {
            throw 'An existing live service owns the page. Its monitor status could not be verified. No second monitor was started.'
        }
        if ($healthy) {
            Write-Host "Page is already running (PID $($page.Id)). Skipping."
        }
        else {
            $started = Start-MarketProcess -Name 'page' -Arguments @(
                '-X', 'utf8', '-m', 'streamlit', 'run', 'app.py', '--server.address', '127.0.0.1',
                '--server.port', "$port", '--server.headless', 'true', '--server.fileWatcherType', 'none'
            )
            for ($attempt = 0; $attempt -lt 40 -and -not $started.Process.HasExited; $attempt++) {
                if (Test-MarketPageHealth) {
                    $page = Get-MarketPageProcess
                    break
                }
                Start-Sleep -Milliseconds 300
            }
            if (-not $page) {
                throw "The page did not start. Check $($started.ErrorLog)"
            }
            Write-Host "Page started (PID $($page.Id))."
        }
        if ($running -or (Test-HourlyMonitorRunning)) {
            Write-Host 'Hourly monitor is already running. Skipping.'
        }
        else {
            $started = Start-MarketProcess -Name 'monitor' -Arguments @('-X', 'utf8', '-m', 'zec_replay', 'monitor')
            $running = $false
            for ($attempt = 0; $attempt -lt 20; $attempt++) {
                if (Test-HourlyMonitorRunning) {
                    $running = $true
                    break
                }
                if ($started.Process.HasExited) {
                    break
                }
                Start-Sleep -Milliseconds 300
            }
            if (-not $running) {
                throw "The hourly monitor did not start. Check $($started.ErrorLog)"
            }
            Write-Host 'Hourly monitor is running. Any new monitor started by this script only analyzes.'
        }
    }
    Write-Host "Dashboard $pageUrl"
    Write-Host "Live monitor ${pageUrl}?view=live"
}
finally {
    Pop-Location
}
