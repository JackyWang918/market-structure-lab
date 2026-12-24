<#
.SYNOPSIS
    一键注册或卸载 Windows 任务计划程序，在工作日 09:30 与 14:45 自动执行 518880 简报。
.EXAMPLE
    .\gold_etf_monitor\register_windows_tasks.ps1
    .\gold_etf_monitor\register_windows_tasks.ps1 -Unregister
#>
param(
    [switch]$Unregister
)

$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $PythonExe)) {
    throw "未找到项目虚拟环境 Python: $PythonExe，请先在项目根目录运行 uv sync。"
}

$Tasks = @(
    @{ Name = "GoldETF518880_Morning_0930";   Time = "09:30"; Args = "-m gold_etf_monitor --once --slot morning" },
    @{ Name = "GoldETF518880_Afternoon_1445"; Time = "14:45"; Args = "-m gold_etf_monitor --once --slot afternoon" }
)

if ($Unregister) {
    foreach ($t in $Tasks) {
        if (Get-ScheduledTask -TaskName $t.Name -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $t.Name -Confirm:$false
            Write-Host "已卸载定时任务: $($t.Name)"
        } else {
            Write-Host "任务不存在（跳过）: $($t.Name)"
        }
    }
    exit 0
}

foreach ($t in $Tasks) {
    $action = New-ScheduledTaskAction -Execute $PythonExe -Argument $t.Args -WorkingDirectory $RepoRoot
    $trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Monday,Tuesday,Wednesday,Thursday,Friday -At $t.Time
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries

    Register-ScheduledTask `
        -TaskName $t.Name `
        -Action $action `
        -Trigger $trigger `
        -Settings $settings `
        -Description "A股华安黄金ETF(518880)价格位置与AI新闻简报（$($t.Time)）" `
        -Force | Out-Null

    Write-Host "已注册定时任务: $($t.Name) -> 工作日 $($t.Time)"
}

Write-Host "`n注册完成！可在 Windows「任务计划程序」中查看，或执行以下命令随时卸载："
Write-Host "  .\gold_etf_monitor\register_windows_tasks.ps1 -Unregister"
