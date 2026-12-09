# =====================================================================
# deploy/windows/native_launch.ps1
# LLBot CLI + 官方 QQ 客户端桥接（native 模式）：LLBot 不会自己拉起 QQ 客户端，
# 需要调一次 POST /api/nativeqq/launch，再轮询 /api/login-info 等上线。
#
# 由 deploy\local.bat 调用（服务器本地文件，不入库）；本脚本可入库、无密钥。
# 鉴权口径与 deploy\README.md §3 一致：X-Webui-Token = sha256(webui_token.txt 明文)。
#
# 用法：
#   powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\native_launch.ps1 `
#       -WebUi http://127.0.0.1:3080 -TokenFile llbot\bin\llbot\data\webui_token.txt `
#       [-TimeoutSec 90] [-KillQQ]
# 退出码：0 = 已在线；1 = 参数/鉴权错误；2 = 超时未上线；3 = launch 接口报错
# =====================================================================
param(
    [string]$WebUi = "http://127.0.0.1:3080",
    [string]$TokenFile = "llbot\bin\llbot\data\webui_token.txt",
    [int]$TimeoutSec = 90,
    [switch]$KillQQ
)
$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Fail([string]$msg, [int]$code) { Write-Host "[native_launch] $msg" -ForegroundColor Red; exit $code }
function Info([string]$msg) { Write-Host "[native_launch] $msg" }

if (-not (Test-Path $TokenFile)) { Fail "找不到 WebUI Token 文件：$TokenFile（见 deploy\README.md §3）" 1 }
$raw = (Get-Content $TokenFile -Raw).Trim()
$sha = [System.Security.Cryptography.SHA256]::Create()
try { $hash = ($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($raw)) | ForEach-Object { $_.ToString("x2") }) -join "" }
finally { $sha.Dispose() }
$headers = @{ "X-Webui-Token" = $hash }

function Get-LoginInfo {
    try { return Invoke-RestMethod -Headers $headers -Uri "$WebUi/api/login-info" -TimeoutSec 10 }
    catch { return $null }
}

if ($KillQQ) {
    Info "清理残留 QQ.exe..."
    Get-Process -Name "QQ" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 2
}

Info "调用 POST /api/nativeqq/launch ..."
try {
    Invoke-RestMethod -Method Post -Headers $headers -Uri "$WebUi/api/nativeqq/launch" -TimeoutSec 30 | Out-Null
} catch {
    $code = $_.Exception.Response.StatusCode.value__
    if ($code -eq 403) { Fail "WebUI Token 校验失败（403）：哈希算错或已锁定（错 3 次锁 1 小时）" 1 }
    Fail "launch 接口报错：$($_.Exception.Message)" 3
}

Info "轮询 /api/login-info 等待上线（最多 $TimeoutSec 秒）..."
$deadline = (Get-Date).AddSeconds($TimeoutSec)
while ((Get-Date) -lt $deadline) {
    $info = Get-LoginInfo
    if ($info -and ($info.online -eq $true -or $info.uin)) {
        Info "已在线：uin=$($info.uin)"
        exit 0
    }
    Start-Sleep -Seconds 3
}
Fail "超时：QQ 客户端未在 $TimeoutSec 秒内上线（看 llbot\logs\core.out）" 2
