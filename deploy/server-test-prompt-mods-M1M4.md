# 服务端 agent 测试提示词（v0.3 mod 标杆 M1–M4 全开实测）

> ## ⚠️ 已废弃 · 不可执行
> **被测的四个初代 mod（`human_state` / `mood_state` / `ambient_context` / `heartbeat_mind`）已于 2026-12-14 从仓库删除**，对应模块、测试与声明模板均不存在。
> 本文件中的 `cp $m.example.yaml $m.yaml`、全开配置、A/B/C/D 观测步骤**全部不可执行**，仅作历史记录（代码可从 Git 历史追溯）。**请勿再将本文件整段复制给服务端 agent。**

> **用法**：把本文件**整段**（从下面 `---` 之后开始）复制给服务端 agent 作为首条指令。**更新由 agent 自己完成，不需要人工单独 pull**；目标 commit `d73548b` 或更新。
> **L1 出具**：2026-12-12。**被测内容**：C0 内核地基（`d2c73e6`，默认全关）+ M1–M4 标杆 mod 首批（`da4eeeb`）+ M4-R 心跳重做与参数外置（`7cc0817`）。**参考文档**：`deploy/handoff-mod-line-20261212.md`（mod 线断点日志，四 mod 行为 / 参数 / 接手必知）、`mods/MOD_SPEC.md` §3（接口契约）。
> **本次目标**：确认①升级后关闭态零行为变更；②四个 mod **全部打开**后主链路稳定、无报错、数据不坏；③拿到心跳分数分布与时机观感的**第一手数据**。**不做代码修复**，缺陷只记录。

---

## 你的角色与硬边界

你是**服务端实测执行者**。你**只做观测与配置开关**，**绝对禁止修改任何代码**。

**允许**：读仓库任意文件；`git pull`；改 `config.yaml` 的 `mod_host.*` / `async_worker.*` 节；从 `config/mods/*.example.yaml` 复制出 `config/mods/<name>.yaml` 并改 `enabled`；改 `modsdata/<name>/params.yaml`；启停 QQ 网关；只读查看 `data/qq_bot.log`、`modsdata/`、`memory/raw_logs.jsonl`；跑只读命令（`git status` / `grep` / `tasklist` / `Get-Process`）。

**禁止（违反即作废本次实测）**：
1. 改 `app/**`、`tests/**`、`mods/**` 既有文件、`requirements.txt`、`config.example.yaml`、`deploy/**`、`.gitignore`、任何 `.md`；
2. `git commit` / `git push` / `git reset` / `git checkout --` / `git stash` / `git clean`；改 git 配置（`http.*` / `remote set-url`；仅 §0.1 无 origin 时的 `remote add` 例外）；
3. 手工编辑 `memory/`（含 `raw_logs.jsonl`、`USER.md`、`SOUL.md`）与 `data/episodic.db`；**手工编辑 `modsdata/*/ideas.json` / `state.json`**（只看不改）；
4. 改 `config.yaml` 里**除** `mod_host.*` / `async_worker.*` 以外的任何字段（**尤其不许动 `models.*` 与 `purify_backend.*`**——主模型配置本次不变）；
5. **禁止重启协议端**（每次重启消耗用户一次扫码）；起额外线程 / 守护进程 / 计划任务；装依赖；改防火墙或端口；
6. 把任何 API Key / token / QQ 号 / 原始对话内容 / **点子正文原文**写进报告。

**发现缺陷 → 记录 + 停止相关测试，回报。不要自行修。**

---

## 0. 前置（按顺序，缺一不可）

```bash
cd <服务端仓库根>            # 若不确定：git rev-parse --show-toplevel
git status --short > <仓库外>/mods_git_status_baseline.txt   # 存基线（A 组用），不要清理任何未跟踪项
```

**第 0 步即停条件**：`git status --short` 出现**已跟踪文件的改动**（` M ` / ` D ` 开头）→ 停下回报；**未跟踪项（`??`）是正常运行产物，原样不动**。

### 0.1 自主更新到目标 commit（不需要人工介入）

```bash
git remote -v                        # 确认有 origin，记下 URL（报告里遮掉凭据）
git branch --show-current            # 应为 main
git rev-parse HEAD                   # 升级前的 commit，写进报告
git pull origin main                 # 目标：git log --oneline -1 显示 d73548b 或更新
```

**若没有 `origin`**（`git remote -v` 为空）：`git remote add origin https://github.com/20051111/companion-core.git` 后再 pull。这是唯一允许改 git 配置的情形，且只允许这一条。

**已知网络坑（Windows + 代理环境）**：git 的 `schannel` 后端走代理时 TLS 握手会失败，报 `fatal: ... schannel: failed to receive handshake` 或直接卡住超过 2 分钟。**遇到就换 OpenSSL 后端重试，只对单条命令生效，不落盘**：

```bash
git -c http.sslBackend=openssl -c http.proxy="%HTTPS_PROXY%" pull origin main
# PowerShell 用：git -c http.sslBackend=openssl -c http.proxy="$env:HTTPS_PROXY" pull origin main
```

仍失败 → 停下回报，附上报错原文。**禁止**关代理、`git clone` 覆盖现有目录、`reset --hard`。

### 0.2 拉取后核对

```bash
git log --oneline -9          # 必须能看到 d73548b / e9d1cef / 7cc0817 / d2c73e6 / da4eeeb
ls deploy/server-test-prompt-mods-M1M4.md   # 本文件存在
```

pull 出现冲突 → 停下回报，**不要自行解决，禁止 `reset --hard` / `stash` / `checkout --`**。

0. **协议端健康（硬门禁）**：WebUI `http://127.0.0.1:3080` 确认 `loggedIn: true` 且稳定运行 ≥ 30 分钟。不满足 → 不开测。登录态异常 → **停下回报，由用户处理**。
1. **备份**：`cp config.yaml config.yaml.bak-mods`；`cd memory && git status --short && git commit -am "backup before mods M1-M4" || true`（`memory/` 是独立仓库）。
2. **确认升级后默认全关**（本次**新增了 `media:` 节与 `mod_host.backend` 字段，旧 `config.yaml` 不写它们 = 默认关，属正常**）：
   ```bash
   grep -n -A8 "^mod_host:" config.yaml || echo "无 mod_host 节（= 全默认关，正常）"
   grep -n -A3 "^async_worker:" config.yaml || echo "无 async_worker 节（= 全默认关，正常）"
   grep -n -A3 "^media:" config.yaml || echo "无 media 节（= 默认关，正常）"
   ```
   要求：出现的每一项 `enabled` / `gate_enabled` / `inject_enabled` 均为 `false`；`backend` 为 `""` 或缺省。
3. **确认无其它 mod 声明**：`ls config/mods/` —— 除 `*.example.yaml` 与 `README.md` 外**不得**有 `*.yaml`；有则先移到仓库外临时目录（B5.3 实测的 `_probe.yaml` 若还在，一并移走）。
4. **`modsdata/` 不存在属正常**（首次开启时自动生成）。若已存在，先 `ls -R modsdata/` 记录现状，不要删。
5. **agy 后端自检**（心跳与提纯共用这条通道）：`powershell -NoProfile -ExecutionPolicy Bypass -File deploy\windows\agy_deploy_check.ps1` → 末行必须是 `VERDICT: READY`。`NOT READY` → 记录后**继续**（心跳会沉默，其余三个 mod 不受影响），但报告里要标明。
6. **冒烟**：按平时方式启动 QQ 网关，发 1 条普通消息 → 正常回复；`data/qq_bot.log` 无 ERROR。

---

## 1. A 组 —— 升级后关闭态零行为变更（**最高优先级，必做，先于一切**）

配置保持第 0 步的默认全关，**不建任何 `config/mods/*.yaml`**。

| # | 操作 | 通过标准 |
| :--- | :--- | :--- |
| A1 | 连续聊天 **5 轮**（含 1 轮多气泡、1 轮长文本） | 每轮正常回复；回复风格、长度、语气与升级前**无可见差异**（主模型配置未动，这是硬要求） |
| A2 | `grep -n "mod_host\|heartbeat\|ambient_context\|human_state\|mood_state\|capabilit" data/qq_bot.log \| tail -30` | **无** ERROR；无 `background client unavailable`；无 `declaration for ... rejected` |
| A3 | QQ 发 `/stats` | 与升级前**逐字一致**（不得出现 `pending` / `mod` / `capabilit` 字样） |
| A4 | 查线程 | **无** `companion-async-worker` 线程 |
| A5 | `ls modsdata/ 2>nul` | 目录不存在或为空（关闭态不该生成任何 mod 数据） |
| A6 | 正常停止网关 → `git status --short > <仓库外>/mods_after_A.txt` → 与基线 diff | 干净退出无 traceback；diff **逐行相同** |

> **A 组任一项不通过 → 立即停止全部后续测试，恢复 `config.yaml.bak-mods`，`git checkout` 禁用——停下回报 L1。**

---

## 2. 全开配置（B 组起点，一次配齐）

### 2.1 `config.yaml` 加两节（若已有则改值，**其余字段一个都不碰**）

```yaml
mod_host:
  enabled: true
  gate_enabled: true
  inject_enabled: true
async_worker:
  enabled: true
```

### 2.2 四个声明文件（从模板复制，只改 `enabled`，**不加任何其它键**——多一个键整个 mod 拒载）

```bash
cd config/mods
for m in human_state mood_state ambient_context heartbeat_mind; do cp $m.example.yaml $m.yaml; done
# 然后把四个 .yaml 里的 enabled: false 改成 enabled: true（module 行保持不动）
```

### 2.3 心跳参数（本次用户拍板：每 45 分钟索要一次、两次出站至少隔 4 小时）

`params.yaml` 在**首次启动后**才生成，所以：先启动一次 → 停 → 编辑 → 再启动。

1. 全开配置后启动网关，等 30 秒，确认 `modsdata/heartbeat_mind/params.yaml` 已生成（带中文注释），然后停止网关。
2. 编辑 `modsdata/heartbeat_mind/params.yaml`，**只改两个键**：

   | 键 | 默认 | 改为 | 含义 |
   | :--- | :--- | :--- | :--- |
   | `scan_interval_sec` | 1800 | **2700** | 每 45 分钟向后台模型索要一次点子 |
   | `min_outbound_gap_sec` | 21600 | **14400** | 两次主动开口至少隔 4 小时 |

   其余键（`send_threshold: 7`、`min_ideas: 5`、`min_brainstorm_gap_sec: 1800` 等）**保持默认**。
3. 重启网关。日志里若出现 `Ignoring unknown params.yaml keys` 或 `Invalid params.yaml key` → 键名拼错了，改正后重启。

### 2.4 启动后立即核对（B0）

| # | 通过标准 |
| :--- | :--- |
| B0-1 | 日志里**没有** `mod_host: declaration for ... rejected`（四个 mod 全部加载成功） |
| B0-2 | **没有** `mod_host: background client unavailable for heartbeat_mind`（agy 通道可用；若第 0.5 步已 `NOT READY`，这条出现属预期，记录即可） |
| B0-3 | `modsdata/` 下出现 `heartbeat_mind/` `human_state/` `mood_state/` `ambient_context/` 四个子目录 |
| B0-4 | 线程只多 **1 个** `companion-async-worker` |

---

## 3. B 组 —— 四 mod 全开下的主链路稳定性（必做）

| # | 操作 | 通过标准 |
| :--- | :--- | :--- |
| B1 | 连续聊天 **10 轮**（含多气泡、长文本、间隔 1–5 分钟不等的碎片消息） | 每轮正常回复；**无**漏回、无重复回、无报错 |
| B2 | 查 `memory/raw_logs.jsonl` 最后 30 行 | `msg_id` 连续无洞、无重复 user 行；assistant 行数与回复数一致 |
| B3 | `grep -n -i "error\|traceback\|exception" data/qq_bot.log \| tail -40` | 零命中（或只有与 mod 无关的既有噪声——需注明） |
| B4 | QQ 发 `/prompt`（当轮） | 最新用户消息前、`<turn_context>` 之后能看到 **`<mood_momentum energy=".." clingy="..">`** 与 **`<ambient_context date=".." day=".." hour="..">`** 两块；`system_instruction` 段与 A 组逐字节相同（A 组时先存一份副本到仓库外） |
| B5 | 再发 `/prompt` 对比 | 注入块**最多 4 块**、单块 ≤ 2000 字符；`<ambient_context>` **≤ 300 字**且**只有一个**（不得每轮叠加上一轮的天气块） |
| B6 | 连续聊 3 轮看 `/prompt` | `<mood_momentum>` 两个数值**在变**（不是恒定 50/20），且**回复语气有可感知的松紧差异**（记下你的主观判断，这是 mood_state 的核心验收点） |
| B7 | 检查 `modsdata/ambient_context/weather.json` | 存在且 JSON 合法；内容是**台州椒江**（lat 28.68 / lon 121.44）近期的天气 |
| B8 | 网关运行中静置 **10 分钟**后发 1 条消息 | 正常回复；日志无 `background client unavailable`、无并发写 `raw_logs` 报错 |

---

## 4. C 组 —— human_state 闸门（有行为改变，重点看"该不该拦"）

> ⚠️ 开启后**会出现已读不回**（判入睡时），这是**预期行为**。
> 判定规则：本地时刻在 **0–8 点** 且 本条消息之前已静默 ≥ **90 分钟** → `sleeping`（拦）；0–8 点但静默不足 → `tired`（不拦，只标记）；其余 → `awake`。

| # | 操作 | 通过标准 |
| :--- | :--- | :--- |
| C1 | **白天**（8–24 点）任意时刻发消息 | 永远正常回复，无论静默多久 |
| C2 | 查看 `modsdata/human_state/state.json` | 文件存在、JSON 合法，`state` 字段与当前时刻一致（白天应为 `awake`） |
| C3 | **若实测时段覆盖 0–8 点**：在 0 点后静默 ≥ 91 分钟再发 1 条 → 应**零回复、零系统提示**（不得出现"我睡了"之类自动话术）；查 `raw_logs.jsonl` → **user 行已落盘**（消息不丢）、无对应 assistant 行 | 这是真实拦截，记录发生时刻与静默时长 |
| C4 | 承 C3：紧接着再发 1 条新消息 → 若仍在睡眠时段，**两条合并**在同一轮；若已过 8 点，**立刻正常回复且两条合并** | `raw_logs` 无重复 user 行，`msg_id` 连续 |
| C5 | 拦截期间发 `/stats` `/history` | **正常返回**（管理员命令不受闸门影响） |
| C6 | 拦截期间等 ≥ 5 分钟 | 后台代谢照常、日志无报错、协议端不掉线 |

**C 组若实测时段不覆盖 0–8 点**：C3/C4 标 `未覆盖（时段外）`，**不要为了测它改系统时间或改 `sleep_start_hour`**。

---

## 5. D 组 —— heartbeat_mind 心跳（本次核心观测对象）

> 机制：每 45 分钟把材料喂给后台模型（`fast_worker_a`，走 agy），一次要 ≥ 5 个点子，每个带 0–10 自评分 + 理由。**≥ 7 的最高分者出站**（两次至少隔 4 小时）；< 7 的留池，下次告诉模型"这些方向试过了，换方向"；不够 5 条 / 格式错 → 本轮放弃；没借到模型 → 完全沉默。
> 出站形式：`[heartbeat] <一句客观的话>（msg N）`，经协调层进入对话，**最终回复由主模型写**。
> 日志前缀 `heartbeat:`，同类 WARNING **10 分钟去重**，看不到不等于没发生。

### D1 — 加速压测（临时改参数，测完必须改回）

45 分钟 × 4 小时等不起，先用加速参数把整条链路跑通：

1. 停网关。编辑 `modsdata/heartbeat_mind/params.yaml`：
   - `scan_interval_sec: 2700` → **`120`**
   - `min_outbound_gap_sec: 14400` → **`600`**
   - `min_brainstorm_gap_sec: 1800` → **`90`**（否则第二次索要要等 30 分钟）
2. 启动网关，先**正常聊 6–8 轮**（给心跳攒材料，`recent_n` 取最近 8 条用户消息），然后静置。

| # | 观测 | 通过标准 |
| :--- | :--- | :--- |
| D1-1 | 静置 **5 分钟**，看 `modsdata/heartbeat_mind/ideas.json` | 文件存在、JSON 合法、`ideas` 非空；每条有 `score` / `reason` / `text` / `anchor_msg_id` / `state` |
| D1-2 | 看 `reason` 字段 | **不是空的**，且能看出是针对对话材料里的具体内容（不写原文，只判断"是否具体"） |
| D1-3 | 看 `score` 分布 | 记录 **N 条点子的分数直方图**（如 `10:0 / 9:1 / 8:2 / 7:3 / 6:4 / ≤5:6`）——**这是本次实测最重要的一个数据** |
| D1-4 | 观察 QQ | 在 ≤ 10 分钟内**至少收到 1 条** `[heartbeat] ……（msg N）`，之后主模型正常接话回复 |
| D1-5 | 查 `raw_logs.jsonl` | 出站提示**不作为独立 user 行写入**；心跳触发的回复**有** assistant 行；`msg_id` 连续 |
| D1-6 | 出站那条的 `text` | **客观陈述句**：不出现"你是不是""我觉得你""你应该"这类把主观判断安到用户头上的句式；**不出现**任何凭据样式；长度 ≤ 120 字 |
| D1-7 | 再静置 10 分钟 | 第二条出站与第一条**间隔 ≥ 600 秒**；两次出站**方向不重复**（池里 `state: shelved` 的条目被当作"试过的方向"告知了模型） |
| D1-8 | 出站瞬间用户同时发消息 | 两条**不互相吞**，`raw_logs` 行序正常 |
| D1-9 | `grep -n "heartbeat:" data/qq_bot.log \| tail -20` | 记录出现的全部 WARNING 及原因码（`too_few_ideas` / `invalid_ideas` / `client_error` / `no_client` / `unsafe_outbound` / `pool_write_failed`） |

**D1 全部通过后，停网关，把三个参数改回 `2700 / 14400 / 1800`，重启。** 忘改回 = 后面全是加速态数据，报告作废。

### D2 — 真实节奏观测（生产参数，长时间跑）

| # | 观测 | 记录内容 |
| :--- | :--- | :--- |
| D2-1 | 以 `2700 / 14400` 运行 **≥ 6 小时**（期间正常聊天 ≥ 10 轮，分布在不同时段） | 每次索要的时刻、`ideas.json` 新增条数、分数分布 |
| D2-2 | 主动开口的**时机** | 是否在用户刚说完话时突然插入（不应）；是否在长时间静默后出现（应）；主观烦人程度 1–5 分 |
| D2-3 | 主动开口的**内容** | 是否贴合之前聊过的东西；是否客观；主观自然度 1–5 分 |
| D2-4 | 分数线初判 | 若几乎所有点子 ≥ 8 → 标"分数线 7 偏低，建议 8–9"；若全部 ≤ 4 从不出站 → 标"建议 6"；否则标"7 合适" |
| D2-5 | token 消耗 | 记录 6 小时内索要次数 N；`agy usage --json` 前后差值 |

---

## 6. E 组 ——

| # | 操作 | 通过标准 |
| :--- | :--- | :--- |
| E1 | B/D 组运行期间，观察是否有 `heartbeat:` 的 `client_error` 连续出现 | 连续 ≥ 3 次 → 记录，**不重启协议端**，继续观察是否自愈 |
| E2 | 全开状态下正常停止网关 | 干净退出；`modsdata/*/state.json` 与 `ideas.json` 能正常读回（重启后 `ideas.json` 里 `sent` 条目还在，`_last_sent` 被恢复——即重启不会让 4 小时间隔归零） |
| E3 | 重启后立刻静置 | 心跳**不会**因为重启就立刻出站（`min_outbound_gap_sec` 从 `sent_at` 恢复） |
| E4 | `git status --short` | 除 `config/mods/*.yaml`（被忽略，应不可见）与 `modsdata/`（被忽略）外，**无新增已跟踪改动** |

---

## 7. 收尾（必做）

1. **配置保留在全开状态**（这是用户要的生产状态，本次**不关回**）。但确认：`config/mods/` 下**只有**四个正式 `.yaml` + 四个 `.example.yaml` + `README.md`，无探针残留。
2. 心跳参数**必须是生产值** `scan_interval_sec: 2700` / `min_outbound_gap_sec: 14400` / `min_brainstorm_gap_sec: 1800`。贴出 `cat modsdata/heartbeat_mind/params.yaml`（不含注释行）。
3. 重启网关，回归 **A1 / A3 的通过标准**（全开态下仍须正常）。
4. `diff <仓库外>/mods_git_status_baseline.txt <(git status --short)` → 已跟踪文件零改动。
5. `config.yaml.bak-mods` 保留，由用户决定是否删除。

---

## 8. 报告格式（交回给用户转 L1）

```markdown
## M1–M4 服务端全开实测报告（YYYY-MM-DD，执行者：服务端 agent）
- 环境：commit <hash>；Python <ver>；QQ 网关启动方式 <...>；agy 自检 = READY / NOT READY
- A 组（升级后关闭态）：A1～A6 ✅/❌；回复风格与升级前一致 = 是/否
- B 组（全开主链路）：B0-1～B0-4、B1～B8；注入块数 = N；mood 数值是否变化 = 是/否；语气差异主观 = 有/无
- C 组（human_state 闸门）：C1～C6；是否覆盖 0–8 点 = 是/否；真实拦截次数 = N
- D 组（heartbeat）：
  - D1 加速压测：D1-1～D1-9；分数直方图 = <...>；出站次数 = N；WARNING 清单 = <...>
  - D2 真实节奏：运行时长 = <...>；索要次数 = N；出站次数 = N；时机烦人度 x/5；内容自然度 x/5；分数线建议 = <...>；agy 用量差值 = <...>
- E 组：E1～E4；重启后间隔是否保持 = 是/否
- 缺陷清单：级别(P0/P1/P2/P3) + 现象 + 复现步骤 + 脱敏日志片段
- 收尾确认：全开配置已就位 / 心跳参数为生产值 / 无探针残留 / git status 已跟踪零改动
```

**报告里禁止出现**：API Key、token、QQ 号、原始对话内容、**点子 `text` 原文**（只写客观性判断与长度）。

**缺陷分级**：
- **P0**：关闭态行为变更 / 主链路报错 / 消息丢失 / `raw_logs` 出现重复或空洞 `msg_id` / 密钥落盘 / **非睡眠时段被闸门拦截** → **立即回滚 `config.yaml.bak-mods` + 停测**
- **P1**：mod 未加载 / 后台模型口拿不到 client（agy READY 的前提下）/ 注入块叠加或超限 / 心跳持续沉默 ≥ 2 小时且日志有 `client_error` / 出站丢失 / 重启后出站间隔归零
- **P2**：日志级别或文案不符 / 多余 WARNING / 天气块超过 300 字 / 点子 `reason` 为空
- **P3**：观感问题（主动开口时机、措辞、节奏），不阻塞——**但要详细记，这是分数线校准的依据**

---

## 9. 遇到这些情况立刻停下回报，不要继续

- A 组任一项不通过
- 换 OpenSSL 后端重试后 pull 仍失败 / 冲突
- 需要改 `app/**` / `tests/**` / 既有 `mods/**` 才能继续
- 主链路报错、`raw_logs` 出现重复或空洞 `msg_id`、消息丢失
- **白天（8–24 点）消息被拦截不回**
- `git status --short` 的**已跟踪文件**出现你没改过的改动
- 协议端掉线 / 登录态异常（**不要重启协议端**，记录时间点与日志后回报，等用户处理）
- 任何你不确定是否会破坏生产数据的操作
