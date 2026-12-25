# Companion-Core: memory/ as its own Git repository + hourly auto-commit.
#   -Init : create memory/.git if missing (identity CompanionBot), first commit, register hourly task
#   (no args): one commit if anything changed; silently exit 0 when clean
# The main repository ignores memory/ entirely (AGENTS.md section 2), so this never touches main history.
param(
    [switch]$Init
)
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$MemoryDir = Join-Path $RepoRoot "memory"
$TaskName = "CompanionMemoryBackup"

if (-not (Test-Path $MemoryDir)) { throw "missing: $MemoryDir" }
if (-not (Test-Path (Join-Path $MemoryDir "SOUL.md"))) { Write-Host "[warn] memory\SOUL.md not found; committing whatever is there" }

# B1' hardening (2026-12-09): this script commits with `git add -A`, so memory\.gitignore
# must block API-key-bearing config.yaml.bak* and test leftovers raw_logs.test*.bak.jsonl.
# Written automatically when missing (self-healing, not limited to -Init).
# NOTE: keep this file ASCII-only (no BOM); PowerShell 5.1 misreads non-ASCII in BOM-less files.
$IgnoreFile = Join-Path $MemoryDir ".gitignore"
if (-not (Test-Path $IgnoreFile)) {
    $IgnoreBody = @(
        "# memory/ standalone Git repo ignore rules (Companion-Core v0.2 B1')",
        "# memory_backup.ps1 commits with 'git add -A'; keep secrets and test leftovers out.",
        "",
        "# --- secrets: config backups containing API keys / endpoints ---",
        "config.yaml",
        "config.yaml.bak*",
        "*.bak-m4",
        "",
        "# --- test leftovers (PLAN 9.5: never push) ---",
        "raw_logs.test*.bak.jsonl",
        "*.bak.jsonl",
        "",
        "# --- temp files ---",
        "*.tmp",
        "*.swp",
        ".DS_Store",
        "Thumbs.db"
    )
    Set-Content -LiteralPath $IgnoreFile -Value $IgnoreBody -Encoding ASCII
    Write-Host "[ok] wrote memory\.gitignore"
}

function Invoke-Git([string[]]$GitArgs) {
    & git -C $MemoryDir @GitArgs
    if ($LASTEXITCODE -ne 0) { throw "git $($GitArgs -join ' ') failed (exit $LASTEXITCODE)" }
}

if ($Init -and -not (Test-Path (Join-Path $MemoryDir ".git"))) {
    Invoke-Git @("init", "-q")
    Invoke-Git @("config", "user.name", "CompanionBot")
    Invoke-Git @("config", "user.email", "companionbot@localhost")
    Invoke-Git @("config", "core.autocrlf", "false")
    Invoke-Git @("config", "commit.gpgsign", "false")
    Write-Host "[ok] initialized memory/.git"
}

if (-not (Test-Path (Join-Path $MemoryDir ".git"))) {
    throw "memory\.git missing; run with -Init first"
}

# B1' hardening (2026-12-09): ignore rules do not apply to already-tracked files.
# If history already contains secret/leftover files, warn only (no auto-removal, to avoid
# touching user data); a human must run: git rm --cached <path>  then re-commit.
$Tracked = & git -C $MemoryDir ls-files
$Leaked = @($Tracked | Where-Object {
    $_ -match '(^|/)config\.yaml(\.bak.*)?$' -or $_ -match '\.bak-m4$' -or $_ -match '\.bak\.jsonl$'
})
if ($Leaked.Count -gt 0) {
    Write-Host "[warn] memory repo already tracks secret/leftover files; run 'git rm --cached <path>' then re-commit:"
    $Leaked | ForEach-Object { Write-Host "       $_" }
}

Invoke-Git @("add", "-A")
$status = (& git -C $MemoryDir status --porcelain)
if ([string]::IsNullOrWhiteSpace(($status -join ""))) {
    Write-Host "[clean] nothing to commit"
} else {
    $Stamp = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Invoke-Git @("commit", "-q", "-m", "auto $Stamp")
    Write-Host "[ok] committed: auto $Stamp"
}

if ($Init) {
    $Script = $PSCommandPath
    $Action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument ("-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$Script`"") -WorkingDirectory $RepoRoot
    $Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(5) -RepetitionInterval (New-TimeSpan -Hours 1) -RepetitionDuration ([TimeSpan]::MaxValue)
    $Settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 10) -MultipleInstances IgnoreNew -StartWhenAvailable -RunOnlyIfNetworkAvailable:$false
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    }
    Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Description "Companion-Core memory/ auto-commit (hourly)" | Out-Null
    Write-Host "[ok] registered hourly task $TaskName"
}
exit 0
