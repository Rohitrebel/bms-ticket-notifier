<#
  Always-on BMS watcher for Windows.

  First time:   copy watcher.env.example to watcher.env and fill it in.
  Run:          powershell -ExecutionPolicy Bypass -File .\run-watcher.ps1
  Auto-start:   .\run-watcher.ps1 -InstallStartupTask   (run once)
  Remove task:  .\run-watcher.ps1 -RemoveStartupTask

  The loop restarts itself if Python crashes.
#>
param(
    [switch]$InstallStartupTask,
    [switch]$RemoveStartupTask
)

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $here
$taskName = "BMS Ticket Watcher"

if ($RemoveStartupTask) {
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
    Write-Host "Removed scheduled task '$taskName'."
    exit 0
}

if ($InstallStartupTask) {
    $script = Join-Path $here "run-watcher.ps1"
    $action = New-ScheduledTaskAction -Execute "powershell.exe" `
        -Argument "-NoProfile -WindowStyle Minimized -ExecutionPolicy Bypass -File `"$script`"" `
        -WorkingDirectory $here
    $trigger = New-ScheduledTaskTrigger -AtLogOn
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 `
        -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName $taskName -Action $action `
        -Trigger $trigger -Settings $settings -Force | Out-Null
    Write-Host "Installed: '$taskName' will start when you log in."
    exit 0
}

# Load settings from watcher.env (KEY=VALUE per line, # for comments)
$envFile = Join-Path $here "watcher.env"
if (-not (Test-Path $envFile)) {
    Write-Host "Missing watcher.env. Copy watcher.env.example to watcher.env and fill it in." -ForegroundColor Red
    exit 1
}
Get-Content $envFile | ForEach-Object {
    $line = $_.Trim()
    if ($line -and -not $line.StartsWith("#") -and $line.Contains("=")) {
        $k, $v = $line.Split("=", 2)
        [Environment]::SetEnvironmentVariable($k.Trim(), $v.Trim().Trim('"'), "Process")
    }
}

$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUNBUFFERED = "1"
$env:BMS_WATCH = "1"
if (-not $env:BMS_STATE_FILE) { $env:BMS_STATE_FILE = "bms_state.local.json" }

if (-not $env:NTFY_TOPIC) {
    Write-Host "NTFY_TOPIC is empty in watcher.env, so no phone alerts will be sent." -ForegroundColor Yellow
}

# Pick a runner: uv if present, otherwise python
if (Get-Command uv -ErrorAction SilentlyContinue) {
    $runner = @("uv", "run", "--frozen", "main.py")
} else {
    $runner = @("python", "main.py")
}

# Keep the PC awake while the watcher runs (no admin needed)
Add-Type -Namespace Win -Name Power -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("kernel32.dll")]
public static extern uint SetThreadExecutionState(uint esFlags);
'@
# ES_CONTINUOUS | ES_SYSTEM_REQUIRED
[void][Win.Power]::SetThreadExecutionState(0x80000001)

$logFile = Join-Path $here "watcher.log"
while ($true) {
    Write-Host "[$(Get-Date -Format s)] starting watcher: $($runner -join ' ')"
    & $runner[0] $runner[1..($runner.Length - 1)] 2>&1 | Tee-Object -FilePath $logFile -Append
    Write-Host "[$(Get-Date -Format s)] watcher exited (code $LASTEXITCODE). Restarting in 15s..." -ForegroundColor Yellow
    Start-Sleep -Seconds 15
}
