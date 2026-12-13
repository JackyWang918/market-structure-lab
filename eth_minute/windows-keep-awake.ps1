[CmdletBinding()]
param(
    [ValidateSet('Install', 'Status', 'Uninstall', 'Watch')]
    [string]$Action = 'Status',
    [string]$DockerPath,
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9_.-]*$')]
    [string]$DockerContext
)

$ErrorActionPreference = 'Stop'
if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {
    throw 'Run this helper in Windows on the Docker Desktop host.'
}

if ($Action -eq 'Watch') {
    if (-not $DockerPath -or -not $DockerContext) {
        throw 'Watch requires DockerPath and DockerContext.'
    }

    Add-Type -TypeDefinition @'
using System;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Threading;

public static class EthMinutePowerWatcher
{
    private const uint Continuous = 0x80000000;
    private const uint SystemRequired = 0x00000001;

    [DllImport("kernel32.dll")]
    private static extern uint SetThreadExecutionState(uint state);

    private static bool CollectorIsRunning(string docker, string context)
    {
        var settings = new ProcessStartInfo
        {
            FileName = docker,
            Arguments = "--context " + context + " container ls --quiet"
                + " --filter label=com.docker.compose.project=market-structure-eth-minute"
                + " --filter label=com.docker.compose.service=collector"
                + " --filter label=com.docker.compose.oneoff=False"
                + " --filter status=running",
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true
        };

        using (var command = Process.Start(settings))
        {
            var output = command.StandardOutput.ReadToEndAsync();
            command.BeginErrorReadLine();
            if (!command.WaitForExit(4000))
            {
                try { command.Kill(); }
                catch (InvalidOperationException) { }
                return false;
            }
            return command.ExitCode == 0 && !String.IsNullOrWhiteSpace(output.GetAwaiter().GetResult());
        }
    }

    public static void Watch(string docker, string context)
    {
        bool holding = false;
        // Keep the acquire and release calls on the same Windows thread.
        try
        {
            while (true)
            {
                bool running = CollectorIsRunning(docker, context);
                if (running != holding)
                {
                    uint state = Continuous | (running ? SystemRequired : 0u);
                    if (SetThreadExecutionState(state) == 0)
                        throw new InvalidOperationException("Cannot update the Windows sleep request.");
                    holding = running;
                }
                Thread.Sleep(5000);
            }
        }
        finally
        {
            if (holding)
                SetThreadExecutionState(Continuous);
        }
    }
}
'@
    [EthMinutePowerWatcher]::Watch($DockerPath, $DockerContext)
    return
}

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$taskName = 'MarketStructure-ETHMinute-KeepAwake-' + $identity.User.Value
$existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue

switch ($Action) {
    'Install' {
        if (-not $DockerPath) {
            $DockerPath = (Get-Command docker.exe -CommandType Application).Source
        }
        $DockerPath = (Get-Item -LiteralPath $DockerPath).FullName
        if (-not $DockerContext) {
            $DockerContext = (& $DockerPath context show | Out-String).Trim()
            if ($LASTEXITCODE -ne 0 -or -not $DockerContext) {
                throw 'Cannot find the Docker context.'
            }
        }

        $powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
        $arguments = ('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy RemoteSigned ' +
            '-File "{0}" -Action Watch -DockerPath "{1}" -DockerContext "{2}"') -f $PSCommandPath, $DockerPath, $DockerContext
        $taskAction = New-ScheduledTaskAction -Execute $powershell -Argument $arguments
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User $identity.Name
        $principal = New-ScheduledTaskPrincipal -UserId $identity.Name -LogonType Interactive -RunLevel Limited
        $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
            -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
            -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)

        if ($existing -and $existing.State -eq 'Running') {
            Stop-ScheduledTask -TaskName $taskName
        }
        Register-ScheduledTask -TaskName $taskName -Action $taskAction -Trigger $trigger `
            -Principal $principal -Settings $settings -Force | Out-Null
        Start-ScheduledTask -TaskName $taskName
        Write-Output "Installed and started the ETH minute collector sleep watcher (Docker context: $DockerContext)."
    }
    'Status' {
        if ($existing) {
            $info = Get-ScheduledTaskInfo -TaskName $taskName
            [pscustomobject]@{
                TaskName = $taskName
                State = $existing.State
                LastRunTime = $info.LastRunTime
                LastTaskResult = $info.LastTaskResult
            }
        } else {
            Write-Output 'The ETH minute collector sleep watcher is not installed.'
        }
    }
    'Uninstall' {
        if ($existing) {
            if ($existing.State -eq 'Running') {
                Stop-ScheduledTask -TaskName $taskName
            }
            Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
        }
    }
}
