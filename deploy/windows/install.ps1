# Companion-Core: register the CompanionQQBot + CompanionLLBot scheduled tasks.
# PowerShell 5.1 compatible. Run from anywhere; the repo root is resolved from this script's location.
#   -SkipLLBot : only register the gateway (if LLBot runs elsewhere)
param(
    [switch]$Uninstall,
    [switch]$SkipLLBot
)
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$GatewayTask = "CompanionQQBot"
$LLBotTask = "CompanionLLBot"
$Python = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$Entry = Join-Path $RepoRoot "app\qq_bot.py"
$OutLog = Join-Path $RepoRoot "data\qq_bot.out.log"
$LLBotDir = Join-Path $RepoRoot "llbot\bin\llbot"
$LLBotNode = Join-Path $LLBotDir "node.exe"
$LLBotCore = Join-Path $LLBotDir "llbot-core.js"
$LLBotLogDir = Join-Path $RepoRoot "llbot\logs"
$LLBotOut = Join-Path $LLBotLogDir "core.out"

function Remove-Task([string]$Name) {
    if (Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $Name -Confirm:$false
        Write-Host "[ok] unregistered $Name"
    }
}

if ($Uninstall) {
    Remove-Task $GatewayTask
    Remove-Task $LLBotTask
    if (-not (Get-ScheduledTask -TaskName $GatewayTask -ErrorAction SilentlyContinue) -and
        -not (Get-ScheduledTask -TaskName $LLBotTask -ErrorAction SilentlyContinue)) { Write-Host "[done] nothing left" }
    exit 0
}

if (-not (Test-Path (Join-Path $RepoRoot "data"))) { New-Item -ItemType Directory -Path (Join-Path $RepoRoot "data") | Out-Null }
$Common = @{
    Trigger   = (New-ScheduledTaskTrigger -AtStartup)
    Settings  = (New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Days 0) -MultipleInstances IgnoreNew -StartWhenAvailable)
    Principal = (New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited)
}

# --- QQ gateway ---
foreach ($p in @($Python, $Entry)) { if (-not (Test-Path $p)) { throw "missing: $p (run uv venv / git pull first)" } }
if (-not (Test-Path (Join-Path $RepoRoot "config.yaml"))) { throw "missing: config.yaml (copy from config.example.yaml)" }
$GatewayAction = New-ScheduledTaskAction -Execute "cmd.exe" -Argument ("/c `"`"$Python`" `"$Entry`" >> `"$OutLog`" 2>&1`"") -WorkingDirectory $RepoRoot
Remove-Task $GatewayTask
Register-ScheduledTask -TaskName $GatewayTask -Action $GatewayAction -Description "Companion-Core QQ gateway (app\qq_bot.py)" @Common | Out-Null
Start-ScheduledTask -TaskName $GatewayTask
Write-Host "[ok] registered and started $GatewayTask"
Write-Host "     python : $Python"
Write-Host "     log    : $OutLog"

# --- LLBot protocol core (must run with cwd = llbot\bin\llbot; its data dir follows cwd) ---
if ($SkipLLBot) {
    Write-Host "[skip] $LLBotTask (-SkipLLBot)"
} else {
    foreach ($p in @($LLBotNode, $LLBotCore)) { if (-not (Test-Path $p)) { throw "missing: $p (copy llbot/ from the dev machine)" } }
    if (-not (Test-Path $LLBotLogDir)) { New-Item -ItemType Directory -Path $LLBotLogDir | Out-Null }
    $LLBotAction = New-ScheduledTaskAction -Execute "cmd.exe" -Argument ("/c `"`"$LLBotNode`" --enable-source-maps --disable-warning=ExperimentalWarning `"$LLBotCore`" --instance default >> `"$LLBotOut`" 2>&1`"") -WorkingDirectory $LLBotDir
    Remove-Task $LLBotTask
    Register-ScheduledTask -TaskName $LLBotTask -Action $LLBotAction -Description "LLBot NTQQ protocol core (OneBot v11 source)" @Common | Out-Null
    Start-ScheduledTask -TaskName $LLBotTask
    Write-Host "[ok] registered and started $LLBotTask"
    Write-Host "     node   : $LLBotNode"
    Write-Host "     cwd    : $LLBotDir"
    Write-Host "     log    : $LLBotOut"
}
Write-Host "     stop   : schtasks /End /TN $GatewayTask | /TN $LLBotTask"
