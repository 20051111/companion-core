param(
    [string]$AgyBin = "$env:LOCALAPPDATA\agy\bin\agy.exe",
    [string]$Model = "gemini-4-neon-medium",
    [string]$Effort = "medium",
    [string]$WorkDir = "C:\Users\Public\companion-agy-cwd",
    [int]$TimeoutSec = 120
)

# ASCII only (PS 5.1 misreads non-ASCII in BOM-less files).
# Read-only deploy precheck: decides whether purify_backend.kind can be agy_cli.
$ErrorActionPreference = 'Continue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$script:pass = 0
$script:fail = 0
function Ok($m) { Write-Output ("  [OK]   " + $m); $script:pass++ }
function Bad($m) { Write-Output ("  [FAIL] " + $m); $script:fail++ }

$denySettings = '{"permissions":{"deny":["command(*)","read_file(*)","write_file(*)","read_url(*)","execute_url(*)","mcp(*)","unsandboxed(*)"]},"toolPermission":"strict","disableSlashCommands":true}'

function Invoke-Agy {
    param([string]$HomeDir, [string]$Prompt)

    $tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("agy_" + [Guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $tmp -Force | Out-Null
    $inFile = Join-Path $tmp 'in.ndjson'
    $outFile = Join-Path $tmp 'out.jsonl'
    $errFile = Join-Path $tmp 'err.txt'
    $logFile = Join-Path $tmp 'agy.log'
    $settingsFile = Join-Path $tmp 'settings.json'
    [System.IO.File]::WriteAllText($settingsFile, $denySettings, (New-Object System.Text.UTF8Encoding($false)))

    $line = '{"event":"user","message":{"content":"' + $Prompt + '"}}' + "`n"
    [System.IO.File]::WriteAllText($inFile, $line, (New-Object System.Text.UTF8Encoding($false)))

    $argList = @(
        '--model', $Model, '--effort', $Effort,
        '--input-format', 'stream-json', '--output-format', 'stream-json',
        '--print-timeout', '90s', '--disable-slash-commands',
        '--settings', $settingsFile,
        '--log-file', $logFile
    )

    $env:USERPROFILE = $HomeDir
    $env:HOME = $HomeDir
    $env:AGY_CLI_DISABLE_AUTO_UPDATE = 'true'
    try {
        $proc = Start-Process -FilePath $AgyBin -ArgumentList $argList -WorkingDirectory $HomeDir `
            -RedirectStandardInput $inFile -RedirectStandardOutput $outFile -RedirectStandardError $errFile `
            -NoNewWindow -PassThru
        $exited = $proc.WaitForExit($TimeoutSec * 1000)
        if (-not $exited) {
            try { $proc.Kill() } catch {}
            return [pscustomobject]@{ Exit = -1; Out = ''; Err = 'TIMEOUT after ' + $TimeoutSec + 's' }
        }
        $proc.WaitForExit()   # ensure ExitCode is populated
        $out = if (Test-Path $outFile) { [System.IO.File]::ReadAllText($outFile) } else { '' }
        $err = if (Test-Path $errFile) { [System.IO.File]::ReadAllText($errFile) } else { '' }
        return [pscustomobject]@{ Exit = $proc.ExitCode; Out = $out; Err = $err }
    } finally {
        Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
    }
}

function Test-Endpoint {
    param([string]$Url, [string]$Method = 'GET')
    try {
        if ($Method -eq 'POST') {
            $r = Invoke-WebRequest -Uri $Url -Method Post -ContentType 'application/json' -Body '{}' -TimeoutSec 25 -UseBasicParsing
        } else {
            $r = Invoke-WebRequest -Uri $Url -Method Get -TimeoutSec 20 -UseBasicParsing
        }
        return "reachable http=" + $r.StatusCode
    } catch {
        $resp = $_.Exception.Response
        if ($resp -ne $null) {
            # Any HTTP status (401/403/404) means TLS + routing work.
            return ("reachable http=" + [int]$resp.StatusCode)
        }
        $m = $_.Exception.Message
        return ("UNREACHABLE: " + $m.Substring(0, [Math]::Min(80, $m.Length)))
    }
}

Write-Output "=== 1. binary ==="
if (Test-Path -LiteralPath $AgyBin) {
    $ver = (& $AgyBin --version 2>&1 | Select-Object -First 1)
    Ok ("agy found: " + $ver)
} else {
    Bad ("agy.exe not found: " + $AgyBin)
    Write-Output ""
    Write-Output "VERDICT: NOT READY - do not enable agy_cli"
    exit 1
}

Write-Output "=== 2. network ==="
if ($env:HTTPS_PROXY) { Ok ("HTTPS_PROXY=" + $env:HTTPS_PROXY) } else { Write-Output "  [WARN] HTTPS_PROXY not set" }
foreach ($pair in @(
    @('antigravity.google', 'https://antigravity.google/api/releases.json', 'GET'),
    @('storage.googleapis.com', 'https://storage.googleapis.com/antigravity-public/', 'GET'),
    @('eligibility endpoint', 'https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist', 'POST')
)) {
    $res = Test-Endpoint -Url $pair[1] -Method $pair[2]
    if ($res -like 'reachable*') { Ok ($pair[0] + " -> " + $res) } else { Bad ($pair[0] + " -> " + $res) }
}

Write-Output "=== 3. cold HOME call (first deploy path) ==="
$cold = Join-Path ([System.IO.Path]::GetTempPath()) ("agycold_" + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $cold -Force | Out-Null
$r = Invoke-Agy -HomeDir $cold -Prompt 'reply OK only'
if ($r.Exit -eq 0 -and $r.Out -match '"status":"SUCCESS"') { Ok "cold call succeeded" }
else { Bad ("cold call failed: exit=" + $r.Exit + " err=" + (($r.Err -split "`n" | Select-Object -First 1))) }
Remove-Item -LiteralPath $cold -Recurse -Force -ErrorAction SilentlyContinue

Write-Output "=== 4. warm HOME call (fixed workdir) ==="
New-Item -ItemType Directory -Path $WorkDir -Force | Out-Null
$r = Invoke-Agy -HomeDir $WorkDir -Prompt 'reply OK only'
if ($r.Exit -eq 0 -and $r.Out -match '"status":"SUCCESS"') { Ok "warm call succeeded" }
else { Bad ("warm call failed: exit=" + $r.Exit + " err=" + (($r.Err -split "`n" | Select-Object -First 1))) }

Write-Output "=== 5. quota ==="
$oldUp = $env:USERPROFILE
$oldHome = $env:HOME
$env:USERPROFILE = $WorkDir
$env:HOME = $WorkDir
try { $usage = (& $AgyBin usage --json 2>&1 | Out-String) } finally { $env:USERPROFILE = $oldUp; $env:HOME = $oldHome }
if ($usage -match 'Weekly Limit Remaining') { Ok "usage query ok" }
else { Bad ("usage query failed: " + $usage.Substring(0, [Math]::Min(80, $usage.Length))) }

Write-Output ""
Write-Output "=== RESULT ==="
Write-Output ("  pass=" + $script:pass + " fail=" + $script:fail)
if ($script:fail -eq 0) {
    Write-Output "  VERDICT: READY - purify_backend.kind can be set to agy_cli"
    exit 0
}
Write-Output "  VERDICT: NOT READY - do not enable agy_cli yet"
exit 1
