[CmdletBinding()]
param(
    [int]$Port = 8520
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.venv\Scripts\python.exe'
$logDir = Join-Path $PSScriptRoot 'data\runtime'
New-Item -ItemType Directory -Path $logDir -Force | Out-Null

# 先停掉已有的 funding_snipe_monitor Python 守护进程与旧面板，避免端口冲突（绝不误杀 powershell 调用壳）
$old = Get-CimInstance Win32_Process | Where-Object {
    $_.ProcessId -ne $PID -and
    $_.Name -match '^python' -and
    $_.CommandLine -match 'funding_snipe_monitor'
}
foreach ($p in $old) {
    Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
}
if ($old) { Start-Sleep -Seconds 1 }

Write-Host "启动本地只读监控面板 http://127.0.0.1:$Port ..."
Start-Process -FilePath $python -WorkingDirectory $root `
    -ArgumentList @('-X', 'utf8', '-m', 'funding_snipe_monitor', 'dashboard', '--port', "$Port") `
    -WindowStyle Hidden `
    -RedirectStandardOutput (Join-Path $logDir 'dashboard.out.log') `
    -RedirectStandardError (Join-Path $logDir 'dashboard.err.log')

Write-Host "完成！请打开 http://127.0.0.1:$Port 查看新加坡「资费反空实盘 & 截面动量模拟」只读监控面板。"
