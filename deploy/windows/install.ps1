# Companion-Core QQ gateway: register the CompanionQQBot scheduled task.
# PowerShell 5.1 compatible. Run from anywhere; the repo root is resolved from this script's location.
param(
    [switch]$Uninstall
)
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$TaskName = "CompanionQQBot"
$Python = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$Entry = Join-Path $RepoRoot "app\qq_bot.py"
$OutLog = Join-Path $RepoRoot "data\qq_bot.out.log"

if ($Uninstall) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "[ok] unregistered $TaskName"
    } else {
        Write-Host "[skip] $TaskName not registered"
    }
    exit 0
}

foreach ($p in @($Python, $Entry)) {
    if (-not (Test-Path $p)) { throw "missing: $p (run uv venv / git pull first)" }
}
if (-not (Test-Path (Join-Path $RepoRoot "config.yaml"))) { throw "missing: config.yaml (copy from config.example.yaml)" }
if (-not (Test-Path (Join-Path $RepoRoot "data"))) { New-Item -ItemType Directory -Path (Join-Path $RepoRoot "data") | Out-Null }

# cmd.exe wrapper so stdout/stderr are appended to a file and the task survives logoff.
$Action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument ("/c `"`"`"$Python`" `"$Entry`" >> `"$OutLog`" 2>&1`"") -WorkingDirectory $RepoRoot
$Trigger = New-ScheduledTaskTrigger -AtStartup
$Settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Days 0) -MultipleInstances IgnoreNew -StartWhenAvailable
$Principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "[ok] replaced existing $TaskName"
}
Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Principal $Principal -Description "Companion-Core QQ gateway (app\qq_bot.py)" | Out-Null
Start-ScheduledTask -TaskName $TaskName
Write-Host "[ok] registered and started $TaskName"
Write-Host "     python : $Python"
Write-Host "     entry  : $Entry"
Write-Host "     log    : $OutLog"
Write-Host "     stop   : schtasks /End /TN $TaskName"
