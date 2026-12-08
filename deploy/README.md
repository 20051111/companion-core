# Companion-Core Windows 服务器部署（S5.26）

> 适用：S5.25（QQ 网关）在本机联调通过之后。服务器只做「拉代码 + 放配置 + 装依赖 + 注册计划任务」，所有脚本已随仓库准备好。
> 全部脚本均为 PowerShell 5.1 兼容（Windows Server 2019/2022 自带），**不需要 NSSM / Docker**。

## 0. 前置条件

| 项 | 要求 |
| :--- | :--- |
| 操作系统 | Windows 10/11 或 Windows Server 2019+（x64） |
| Python | 3.12（与本地 `.venv` 一致；用 `uv` 建虚拟环境） |
| Git | 任意近期版本 |
| 协议端 | **LLBot（LuckyLillia）Desktop**，与本机联调时同一版本（v9.0.12） |
| QQ 账号 | **小号**登录 LLBot（LLBot 官方提醒：Bot 号与常用号勿同 IP/设备）；**大号**为管理员 |
| 端口 | `3001`（OneBot 正向 WS，仅 `127.0.0.1`）、`3080`（LLBot WebUI，仅本机） |

## 1. 部署清单（按顺序执行）

```powershell
# 1) 拉代码（在仓库目录）
git pull

# 2) 放配置：复制 config.example.yaml 为 config.yaml，填入：
#    - api_keys.* / endpoints.* / models.*（与本地一致）
#    - window.hard_limit_tokens: 35000 / evict_target_tokens: 15000（生产值）
#    - qq.enabled: true
#    - qq.admin_user_ids: [<大号 QQ>]
#    - qq.onebot_access_token: "<与 LLBot 侧一致的 token>"
#    - logging.file: "data/qq_bot.log"（可选，服务器无终端时建议开）
copy config.example.yaml config.yaml
notepad config.yaml

# 3) 装 Python 依赖（本机 .venv 由 uv 创建，内部无 pip；uv 路径按服务器实际位置调整）
uv venv .venv --python 3.12
uv pip install -r requirements.txt --python .venv\Scripts\python.exe

# 4) 装 LLBot Desktop：解压 LuckyLillia-Desktop-win-x64.zip → 启动 → 小号扫码登录
#    WebUI http://127.0.0.1:3080 → 插件市场装「OneBot 11」→ 新建正向 WS 服务端：
#      host 127.0.0.1 / port 3001 / token <同 config.yaml> / messageFormat array / reportSelfMessage false

# 5) 初始化 memory/ 独立 Git + 注册每小时自动提交
powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\memory_backup.ps1 -Init

# 6) 注册并启动 QQ 网关计划任务
powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\install.ps1

# 7) 验收：用大号给小号发 /stats → 应回三项；再发一句话 → 正常回复
schtasks /Query /TN CompanionQQBot /V /FO LIST | findstr /I "状态 Status"
```

## 2. 脚本说明

| 脚本 | 作用 | 计划任务名 |
| :--- | :--- | :--- |
| `deploy/windows/install.ps1` | 注册 `CompanionQQBot`：开机自启 + 崩溃后 1 分钟重启 + 工作目录 = 仓库根，执行 `.venv\Scripts\python.exe app\qq_bot.py`，stdout/stderr 追加到 `data\qq_bot.out.log`；注册后立即启动 | `CompanionQQBot` |
| `deploy/windows/memory_backup.ps1` | `-Init`：在 `memory/` 建**独立 Git 仓库**（`.git` 在 `memory/` 内，主仓库 `.gitignore` 已忽略整个目录），设仓库级 `user.name/email` 为 `CompanionBot`，首次提交；之后每次运行 `git add -A && git commit -m "auto <本地时间>"`，无改动则跳过。`-Init` 同时注册每小时任务 | `CompanionMemoryBackup` |
| `deploy/windows/uninstall.ps1` | 反注册上述两个计划任务（不删数据、不删 `memory/.git`） | — |

手动执行备份：`powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\memory_backup.ps1`
手动停止网关：`schtasks /End /TN CompanionQQBot`；查看日志：`Get-Content data\qq_bot.out.log -Tail 50 -Wait`

## 3. 升级流程

```powershell
schtasks /End /TN CompanionQQBot      # 停网关
git pull                              # 拉新代码
uv pip install -r requirements.txt --python .venv\Scripts\python.exe   # 依赖有变时
schtasks /Run /TN CompanionQQBot      # 起网关
```

`memory/` 独立仓库不受主仓库 `git pull` 影响；回滚主仓库代码不需要动 `memory/`。

## 4. 故障排查

| 现象 | 看哪里 |
| :--- | :--- |
| 计划任务状态不是 Running | `data\qq_bot.out.log`（启动失败会打印 `启动失败：<原因>`） |
| 网关起但 QQ 不回 | `data\qq_bot.log`（`logging.file`）找 `ws connect` / `reconnect` / `403`；403 = token 不一致 |
| LLBot 掉线 | LLBot WebUI 重新扫码；网关会按 1→2→4…→60s 退避自动重连 |
| 小号被风控 | LLBot 官方口径：解除限制后重新登录；勿与大号同 IP/设备 |
