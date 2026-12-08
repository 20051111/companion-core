# Companion-Core: unregister the two scheduled tasks (keeps data and memory/.git untouched).
$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path

foreach ($Name in @("CompanionQQBot", "CompanionLLBot", "CompanionMemoryBackup")) {
    $Task = Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
    if ($Task) {
        if ($Task.State -eq "Running") { Stop-ScheduledTask -TaskName $Name }
        Unregister-ScheduledTask -TaskName $Name -Confirm:$false
        Write-Host "[ok] unregistered $Name"
    } else {
        Write-Host "[skip] $Name not registered"
    }
}
Write-Host "memory/ data and its .git are left in place. Repo root: $RepoRoot"
exit 0
