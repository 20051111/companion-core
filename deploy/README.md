# Companion-Core Windows 服务器部署（S5.26）

> 前提：本机 S5.25 联调已通过。服务器只做「拷文件 + 拉代码 + 放配置 + 注册计划任务」。
> 全部脚本 PowerShell 5.1 兼容（Windows Server 2019/2022 自带），**不需要 NSSM / Docker**。

## 0. 前置条件

| 项 | 要求 |
| :--- | :--- |
| 操作系统 | Windows 10/11 或 Windows Server 2019+（x64） |
| Python | 3.12（用 `uv` 建虚拟环境，与本地一致） |
| Git | 任意近期版本 |
| LLBot | **从本机整目录拷贝**（`llbot/`，含内置 Node 26 + 已装插件 + Auth Token + 登录态） |
| 端口 | `3001`（OneBot 正向 WS，仅 `127.0.0.1`）、`3080`（LLBot WebUI，仅本机）——都不对外 |

## 1. 准备部署材料（本机准备，服务器拉代码）

**代码一律通过 `git clone` 获取（见 §5.2，不要用 `git archive` 打包 zip）**；仅需从本机安全拷贝被 `.gitignore` 忽略的数据与协议端文件：

```powershell
# 仅压缩本地协议端与个人数据（不包含主仓库代码）
Compress-Archive -Path llbot -DestinationPath llbot.zip   # LLBot 协议端（~140 MB，含登录态）
# 另外手动带上：config.yaml、memory\（SOUL.md / USER.md / raw_logs.jsonl / archive\）、data\episodic.db
```

**为什么整目录拷 `llbot/`**：登录态（`bin\llbot\data\plugin-data\…\qq-session-*.json`）和机器 GUID（`machine_guid.bin`）绑定，Auth Token（`auth_token.txt`）也在里面。整目录拷过去**可能**免扫码；若 QQ 因 IP 变化要求重新验证，按 §4 扫码。

## 2. 服务器上执行（按顺序）

下文以 `E:\qqbot` 为例；全部脚本使用 `$PSScriptRoot` 相对解析，不依赖盘符。如部署在 Linux / Docker 容器环境，请同时设置环境变量 **`TZ=Asia/Shanghai`**（或对应目标时区）以保证系统日志与时间戳与 `config.yaml` 的 `timezone` 一致：

```powershell
# 1) 克隆主仓库并迁入本地数据（config.yaml / memory\ / data\ / llbot\）
git clone https://github.com/20051111/companion-core E:\qqbot
cd E:\qqbot
# 解压 llbot.zip，并放入从本机拷贝的 config.yaml、memory\、data\episodic.db
# 确认目录内有 app/ tests/ deploy/ llbot/ memory/ data/ config.yaml README.md ...

# 2) 装依赖（uv 路径按服务器实际位置调整）
uv venv .venv --python 3.12
uv pip install -r requirements.txt --python .venv\Scripts\python.exe

# 3) 核对 config.yaml（不要把 Key 打到屏幕）：只需确认这几项
#    window.hard_limit_tokens: 35000 / evict_target_tokens: 15000
#    qq.enabled: true / admin_user_ids: [<大号 QQ>]
#    logging.file: "data/qq_bot.log"   ← 服务器无终端，建议开

# 4) 先手动跑一次 LLBot 核心，确认能自动登录（登录态随包带过来了，可能免扫码）
cd llbot\bin\llbot
node.exe --enable-source-maps --disable-warning=ExperimentalWarning llbot-core.js --instance default
#    看到 "UIN: <小号QQ>" 和 "OneBot V11 WebSocket server started 127.0.0.1:3001" 即 OK，Ctrl-C 停掉
cd ..\..

# 5) 若上一步没自动登录（IP 变了 QQ 要求验证）→ 扫码，见 §4

# 6) 初始化 memory/ 独立 Git + 每小时自动提交
powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\memory_backup.ps1 -Init

# 7) 注册并启动计划任务（CompanionQQBot + CompanionLLBot，见 §3）
powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\install.ps1

# 8) 验收：大号给小号发 /stats → 应回状态统计
```

## 3. 计划任务说明

| 脚本 | 任务名 | 内容 |
| :--- | :--- | :--- |
| `deploy/windows/install.ps1` | `CompanionQQBot` | `.venv\Scripts\python.exe app\qq_bot.py`，开机自启 + 崩溃 1 分钟重启，输出追加到 `data\qq_bot.out.log` |
| `deploy/windows/install.ps1` | `CompanionLLBot` | `llbot\bin\llbot\node.exe llbot-core.js --instance default`（工作目录 `llbot\bin\llbot`，**必须**——数据目录跟 cwd），输出追加到 `llbot\logs\core.out`；同样开机自启 + 崩溃重启 |
| `deploy/windows/memory_backup.ps1` | `CompanionMemoryBackup` | 每小时 `git add -A && git commit` `memory/`（独立仓库，主仓库 `.gitignore` 已忽略） |
| `deploy/windows/uninstall.ps1` | — | 反注册上述三个任务（不删数据） |

手动：`schtasks /End /TN CompanionQQBot`、`schtasks /Run /TN CompanionLLBot`；看日志 `Get-Content data\qq_bot.out.log -Tail 50 -Wait`。

## 4. 需要重新扫码时（服务器无 GUI）

LLBot 登录走 HTTP API，不需要桌面：

```powershell
# 1) 确保 LLBot 在跑（计划任务或手动）
# 2) WebUI 密码（明文，用它算哈希）
$type  = Get-Content llbot\bin\llbot\data\webui_token.txt -Raw
$hash  = [BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash([Text.Encoding]::UTF8.GetBytes($type.Trim()))).Replace('-','').ToLower()
# 3) 取二维码（180 秒有效）
$qr = Invoke-RestMethod -Headers @{'X-Webui-Token'=$hash} 'http://127.0.0.1:3080/api/login-qrcode?refresh=1'
[IO.File]::WriteAllBytes("$PWD\qrcode.png", [Convert]::FromBase64String($qr.data.pngBase64QrcodeData.Split(',')[1]))
#    把 qrcode.png 下载到手机（或打印/远程桌面看），用小号 QQ 扫
# 4) 轮询直到 online=true
Invoke-RestMethod -Headers @{'X-Webui-Token'=$hash} 'http://127.0.0.1:3080/api/login-info'
# 5) 成功后设自动登录（下次重启免扫）
Invoke-RestMethod -Method Put -Headers @{'X-Webui-Token'=$hash} -ContentType 'application/json' `
  -Body '{"config":{"autoLoginUin":"<小号QQ>"}}' 'http://127.0.0.1:3080/api/plugins/<nt-protocol 插件 id>/config'
#    插件 id 查法：Invoke-RestMethod -Headers @{'X-Webui-Token'=$hash} 'http://127.0.0.1:3080/api/plugins' | % data | ? packageName -like '*nt-protocol*' | % id
```

**坑（本机实测踩过）**：
- `X-Webui-Token` 是 **sha256(明文密码)**，不是明文；错 3 次锁 1 小时
- 登录路由前缀是 `/api/`（不是 `/api/ntqq/`）
- LLBot 核心**必须**在 `llbot\bin\llbot\` 下启动，否则把当前目录当数据目录，Token/登录态全找不到
- Auth Token（`auth_token.txt`）是 LLBot 纯协议登录的授权，从 `auth.luckylillia.com` 申请，和 QQ 号无关；服务器上用同一个文件即可

## 5. 升级

```powershell
schtasks /End /TN CompanionQQBot
git fetch origin
git reset --hard origin/main          # 服务器仓库若曾 git init 过，pull 会报分叉；reset 只动被跟踪文件
uv pip install -r requirements.txt --python .venv\Scripts\python.exe   # 依赖有变时
schtasks /Run /TN CompanionQQBot
```

`memory/` 独立仓库不受升级影响；LLBot 不随主仓库升级（它自己有更新机制，`llbot\bin\llbot\` 下的 `更新日志.txt`）；`config.yaml` / `data/` / `llbot/` 均被 `.gitignore` 忽略，`reset --hard` 不会碰。

### 5.1 服务器本地改动一律放 `deploy\local.bat`（**升级不覆盖**）

`启动QQ机器人.bat` 是被跟踪文件，**不要直接改它**——下次 `reset --hard` 会被抹回去（v0.1.6 升级时已踩过：HF 镜像丢失导致嵌入模型加载失败、检索瘫疾）。bat 在最开头会 `call deploy\local.bat`（若存在），该文件被 `.gitignore` 忽略。

```powershell
copy deploy\local.example.bat deploy\local.bat   # 然后按需取消注释
```

服务器常见的 4 项本地覆盖（详见模板内注释）：

| 需求 | 放哪 | 说明 |
| :--- | :--- | :--- |
| **HF 镜像** | `deploy\local.bat`：`set HF_ENDPOINT=https://hf-mirror.com` | 国内服务器无法直连 huggingface.co 时**必开**，否则 `Qwen/Qwen3-Embedding-0.6B` 下载失败 |
| **native QQ 桥接** | `deploy\local.bat` 调 `deploy\windows\native_launch.ps1` | LLBot CLI + 官方 QQ 客户端 hook 模式才需要；脚本已入库，参数见文件头 |
| **清理残留 QQ.exe** | `native_launch.ps1 -KillQQ` | 有头模式下防 hook 附着到错误实例 |
| **网关日志落盘** | `config.yaml`：`logging.file: data/qq_bot.out.log` | **不用改代码**，`logging.file` 非空即挂 FileHandler |

**升级前自检**：`git status --short` 里**不应**出现 `启动QQ机器人.bat` 被修改（`M`）；若有，先把改动搬到 `deploy\local.bat` 再 `reset`。

### 5.2 不要用 `git archive` zip 部署

zip 里没有 `.git`，后续对齐时本地改动在 `git status` 里是未跟踪 `??`，**看不出与上游的差异**，`reset --hard` 前极易被误删。服务器一律用 `git clone`；已经用 zip 的实例先 `git init` → `git remote add origin <url>` → `git fetch origin` → 把本地改动搬到 `deploy\local.bat` → `git reset --hard origin/main`。

## 6. 故障排查

| 现象 | 看哪里 |
| :--- | :--- |
| 计划任务不是 Running | `data\qq_bot.out.log`（启动失败会打印 `启动失败：<原因>`）；`llbot\logs\core.out` |
| 网关起但 QQ 不回 | `data\qq_bot.log` 找 `onebot connected` / `retrying`；`403` = OneBot token 不一致（两边都空即可） |
| LLBot 掉线 | §4 重新扫码；网关会按 1→2→4…→60s 自动重连 |
| 小号被风控 | LLBot 官方口径：解除限制后重新登录；**勿与大号同 IP/设备** |
| WebUI 403「Token 校验失败」 | 哈希算错或锁了，等 1 小时 |

## 7. 提纯后端配置与自检（支持 `openai` BYOK 与 `agy_cli` 双选）

v0.3.1 起，记忆提纯、近况摘要与 C7 v8 三项分流均支持 **`openai`（OpenAI 兼容 API / BYOK）** 与 **`agy_cli`（Antigravity CLI）** 两种后端二选一（不做隐式双后端自动切换；网络异常时归档原文自动标 `pending` 落盘，恢复后由 `/purify` 或后台定时器补齐）：

- **纯 API Key（BYOK，`purify_backend.kind: openai`）**：直接参考根目录 `config.byok.example.yaml`，无需安装 `agy.exe`、无需运行下方自检脚本；后台凭据默认继承主对话槽位（也可通过 `background_api` 单独指定）。
- **选用 `agy_cli` 后端时，启用前必须全绿**（在服务器仓库根、以**运行网关的同一账号**执行）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\agy_deploy_check.ps1
```

脚本只读，逐项输出 `[OK]` / `[FAIL]`，末行给出 `VERDICT: READY` / `NOT READY`。它检查：`agy.exe` 存在与版本、`HTTPS_PROXY`、`antigravity.google` / `storage.googleapis.com` / **eligibility 端点**（`daily-cloudcode-pa.googleapis.com`，冷启动必需）可达性、冷 HOME 与热 HOME 各一次最小调用、`agy usage`。

| 不绿时怎么办 | |
| :--- | :--- |
| `agy.exe not found` | 装 agy 1.5.27：下载 `%LOCALAPPDATA%\agy\bin\agy.exe`，核对官方 manifest 的 sha512 与 Authenticode 签名（Google LLC），把该目录加入用户 PATH。**不要执行远程安装脚本** |
| 三个端点 `UNREACHABLE` | 代理规则需覆盖 `*.googleapis.com`（尤其 `daily-cloudcode-pa`）与 `antigravity.google`；出口地区必须被 Google 支持（出现 `User location is not supported` 即换节点） |
| `cold call failed: Eligibility check failed` | 同上，端点不通；**热 HOME 靠缓存能跑但缓存过期后也会失败**，必须修网络 |
| `Please sign in` | 远程桌面里以运行账号开一次交互式 `agy` 完成浏览器 OAuth；凭据存 Windows Credential Manager，**计划任务/服务方式运行时必须能访问该凭据** |
| `FAILED_PRECONDITION` | 代理出口地区不支持 |

**config.yaml 要点**（字段见 `config.example.yaml` 的 `purify_backend`）：

- `command` 填 `agy.exe` **绝对路径**（子进程不一定继承你的 PATH）；
- `workdir` 填**固定的、已初始化的隔离目录**（如 `C:\Users\Public\companion-agy-cwd`），运行账号可写；**不要用每次新建的临时目录**（冷启动依赖 eligibility 端点）；该目录同时是 `USERPROFILE`/`HOME` 覆盖目标，用来屏蔽全局 `~\.gemini` 规则与插件注入；
- 用户级环境变量 `AGY_CLI_DISABLE_AUTO_UPDATE=true`，升级走人工 `agy update`；
- `timeout_seconds` 要大于 `print_timeout`（建议 420 / `5m`）。

**运行中观察**：`/purify` 手动补齐；`agy usage --json` 看配额（Gemini 组按周 + 5 小时限额，与 Antigravity IDE 共享）；日志里 `提纯积压告警` 表示 pending ≥ 5 条或最老超过 24h。
