[CmdletBinding()]
param(
    [switch]$Live,
    [int]$Port = 8510
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
$logDir = Join-Path $PSScriptRoot 'data\runtime'
New-Item -ItemType Directory -Path $logDir -Force | Out-Null

$modeName = if ($Live) { 'LIVE' } else { 'DRY_RUN' }
$modeArg = if ($Live) { '--live' } else { '--dry-run' }
$modeLabel = if ($Live) { 'LIVE (实盘)' } else { 'DRY_RUN (模拟)' }

# 先停掉已有的 eth_pulse_live 守护与旧看板，避免端口和模式冲突
$old = Get-CimInstance Win32_Process | Where-Object {
    $_.ProcessId -ne $PID -and $_.CommandLine -match 'eth_pulse_live'
}
foreach ($p in $old) {
    Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
}
if ($old) { Start-Sleep -Seconds 1 }

# 注入环境变量，确保守护进程和看板的模式 100% 一致
$env:ETH_PULSE_MODE = $modeName

Write-Host "启动 eth_pulse_live [$modeLabel] 守护进程..."
Start-Process -FilePath $python -WorkingDirectory $root `
    -ArgumentList @('-X', 'utf8', '-m', 'eth_pulse_live', 'run', $modeArg) `
    -WindowStyle Hidden `
    -RedirectStandardOutput (Join-Path $logDir 'worker.out.log') `
    -RedirectStandardError (Join-Path $logDir 'worker.err.log')

Write-Host "启动监控看板 http://127.0.0.1:$Port ..."
Start-Process -FilePath $python -WorkingDirectory $root `
    -ArgumentList @('-X', 'utf8', '-m', 'eth_pulse_live', 'dashboard', '--port', "$Port") `
    -WindowStyle Hidden `
    -RedirectStandardOutput (Join-Path $logDir 'dashboard.out.log') `
    -RedirectStandardError (Join-Path $logDir 'dashboard.err.log')

Write-Host "完成！当前模式：$modeLabel ｜ 请打开或刷新 http://127.0.0.1:$Port 查看监控面板。"
