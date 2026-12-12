# B5.3 服务端实测方案（交给服务端 agent 执行）

> **出具**：L1 架构总师，2026-12-12。**执行**：服务端 agent（或用户手动）。**结论回填**：`PLAN.md` §4「返工记录 / 实测回填」——**只写结论与指标，严禁贴原始对话内容**。
> **对应批次**：`PLAN.md` §10.2.14（B5.3）—— QQ 入口挂钩接线 + symlink 用例去依赖化。
> **本方案性质**：B5.3 的单元测试已全离线覆盖逻辑；**服务端实测只为验证「真实 QQ 通道 + 真实进程生命周期 + 真实 mod 加载」这三类单测覆盖不到的东西**。

---

## 0. 前置（必须按顺序做，缺一不可）

| 步 | 动作 | 判据 |
| :--- | :--- | :--- |
| 0.0 | **协议端健康（2026-12-12 新增，硬门禁）**：WebUI `http://127.0.0.1:3080` 确认 **`loggedIn: true`** 且协议端**已稳定运行 ≥ 30 分钟**（当日无掉线记录）；不满足 → **不开测**。**全程禁止重启协议端**（每次重启消耗用户一次扫码；登录态丢失时自动登录必失败、WS 3001 随即关闭，用户来不及扫码）；根因不明时**先只读诊断**（`data/qq_bot.log` / WebUI `/api/login-info` / `nt-protocol` 数据目录），不得靠重启试错 | `loggedIn: true` + 稳定 ≥ 30 分钟 |
| 0.0b | **存 git 基线（A6 用）**：`git status --short > <仓库外>/b53_git_status_baseline.txt`。**未跟踪项是服务器正常运行产物，原样不动、不清理、全程禁 `git add`**；仅「已跟踪文件有改动」才停 | 基线文件已存 |
| 0.1 | **备份**：`memory/`（独立仓库）先 `git status` 干净 + 手动 `git commit -am "backup before B5.3"`；`config.yaml` 复制一份为 `config.yaml.bak-b53` | 两份备份存在 |
| 0.2 | **拉代码**：主仓库 `git pull`（应包含 B5.3 合入 commit + 本文件） | `git log --oneline -5` 可见 B5.3 |
| 0.3 | **确认默认全关**：`config.yaml` 中 `mod_host.enabled` / `mod_host.gate_enabled` / `mod_host.inject_enabled` / `mod_host.backend` / `async_worker.enabled` **全部为 `false` / `""`**（**B5.3 不需要任何新字段**；缺节也照常启动） | `grep -n "mod_host" -A6 config.yaml` |
| 0.4 | **确认无 mod**：`<repo_root>/config/mods/` 下**除 `*.example.yaml` 外无任何 `*.yaml`**（有则本轮先移走） | `ls config/mods` |
| 0.5 | **冒烟**：重启 QQ 网关（`启动QQ机器人.bat` 或服务化入口），发一条普通消息 | 正常回复；`data/qq_bot.log` 无 ERROR |

**⚠️ 铁律**：本轮**只允许在服务端读 `memory/`、`data/`**；**严禁**手工编辑 `memory/`、`data/episodic.db`、`app/`、`tests/`。发现问题 → 记录 + 回报，**不得自行改代码**。

---

## 1. A 组 —— 关闭态零行为变更（**必做，最高优先级**）

> 目的：证明「接线了但没开」= 用户完全无感。这是 B5.3 的总红线。

| # | 操作 | 期望（不符即 **P0 缺陷**） |
| :--- | :--- | :--- |
| A1 | 默认配置（0.3 全部为关）下连续聊天 **5 轮**（含 1 轮多气泡、1 轮长文本） | 每轮正常回复；气泡条数 / 文本与接线前**观感一致**；无新增系统提示、无多余消息 |
| A2 | 查 `data/qq_bot.log` | **无** `mod_host` 相关 ERROR / WARNING；**无** `mod scheduled job` 相关行 |
| A3 | QQ 发 `/stats` | 输出与接线前**逐字一致**（**不得**新增任何行，尤其不得出现 `pending` / `mod` 字样） |
| A4 | 查进程线程数（任务管理器 / `Get-Process` 线程列） | **无** `companion-async-worker` 线程（`async_worker.enabled=false` → 零线程） |
| A5 | 正常停止网关（Ctrl+C 或服务停止） | 干净退出，无 traceback；`data/qq_bot.log` 末行附近**无** `mod_host` 报错 |
| A6 | `git status --short`（主仓库）与第 0.0b 步基线 `diff` | **逐行相同**（未跟踪运行产物原样不动；已跟踪文件零改动）；`memory/` 仓库仅可能有 B4 自动 commit |

**A 组任一项不通过 → 立即停止后续测试，回报 L1，不要继续往下开开关。**

---

## 2. B 组 —— 生命周期与调度（需开 `mod_host` + `async_worker`）

> 准备：放一个**一次性探针 mod**（只用于本次实测，测完删除）：
> `<repo_root>/mods/_probe/__init__.py` 内容为下述 4 个函数 + 一个 `scheduled_jobs()`；声明文件 `<repo_root>/config/mods/_probe.yaml`：
> ```yaml
> enabled: true
> module: mods._probe
> ```
> 探针 mod **只写日志**（`logging.getLogger("mods._probe")`），**不得**写 `memory/` / `data/`，**不得**起线程，**不得**发消息。

| # | 操作 | 期望 |
| :--- | :--- | :--- |
| B1 | `mod_host.enabled: true`（其余仍关）→ 重启网关 | 启动日志出现 **恰 1 条** `mods._probe` 的 `on_process_start` 记录 |
| B2 | 聊天 2 轮 | 每轮 **1 条** `on_turn_start` + **1 条** `on_turn_end`（`reply` 长度 > 0）；**不多不少** |
| B3 | 正常停止网关 | **恰 1 条** `on_session_end` + **恰 1 条** `on_process_stop` |
| B4 | `async_worker.enabled: true` + 探针 `scheduled_jobs()` 返回 `((5.0, cb),)` → 重启后静置 **20 秒** | `cb` 被调用 **3～4 次**（5 秒间隔，允许 ±1）；线程数 **只多 1 个**（`companion-async-worker`），**不得**出现第二个调度线程 |
| B5 | B4 运行中连续聊天 3 轮 | 回复正常；后台代谢**不抢跑**（`is_busy` 生效：聊天期间不得出现「后台任务与主链路并发写 `raw_logs`」的报错） |
| B6 | 把探针 `on_turn_start` 改成 `raise RuntimeError("probe")` → 聊天 1 轮 | **主链路正常回复**；日志 **恰 1 条** `mod_host: mods._probe.on_turn_start failed` ERROR（带 traceback）；其它轮次不受影响（**挂钩 7 隔离**） |
| B7 | 恢复探针 → `async_worker.enabled: false` → 重启 | **零** job 执行；日志至多 **1 条** `mod scheduled jobs ignored: async_worker.enabled=false` WARNING |

---

## 3. C 组 —— 动态区注入（挂钩 2）

> 探针 `dynamic_blocks(turn)` 返回 `("<probe>测试块</probe>",)`；配置 `mod_host.inject_enabled: true`。

| # | 操作 | 期望 |
| :--- | :--- | :--- |
| C1 | 聊天 1 轮，QQ 发 `/prompt` 看当轮 prompt 预览 | 注入块出现在 **最新用户消息之前**、`<turn_context>` 之后；块内 `<` `>` 已被转义（`&lt;probe&gt;`）；**`system_instruction` 内绝对没有该块** |
| C2 | 同上，检查 `system_instruction` 段 | 与关闭态**逐字节相同**（Prompt Cache 静态头未被污染） |
| C3 | 探针返回 6 个块 | 实际注入 **≤ 4 块**（`MAX_DYNAMIC_BLOCKS`）；单块超 2000 字符被截断 |
| C4 | `inject_enabled: false` → 重启 → 聊天 1 轮 | prompt 中**无**注入块；输出与 A 组逐字节一致 |

---

## 4. D 组 —— 推理闸门（挂钩 8，**有行为改变，谨慎**）

> 探针 `gate_signal(turn)` 返回 `GateSignal(state="sleeping", wake_at=<now+3600>)`；配置 `mod_host.gate_enabled: true`。
> **⚠️ 开启后会出现「已读不回」，这是预期行为，不是故障。测完必须关回 `false`。**

| # | 操作 | 期望 |
| :--- | :--- | :--- |
| D1 | 开启闸门 → 聊天 1 轮 | **QQ 侧零回复、零系统提示**（不得出现「我睡了」之类的自动话术）；日志无 ERROR |
| D2 | 查 `memory/raw_logs.jsonl` | **user 行已落盘**（消息不丢）；**无** 对应 assistant 行 |
| D3 | QQ 发 `/stats` | 输出**仍与 A3 逐字一致**（**不得**新增 pending 行） |
| D4 | 把探针改为返回 `GateSignal(state="awake")` → 聊天 1 轮 | 正常回复；`raw_logs` 中 user 行**只有 1 条**（放行搭便车**不重复 append**，`msg_id` 连续无洞） |
| D5 | 探针改回 `sleeping` → 拦截 1 轮 → 再改 `awake` 并**立刻发 1 条新消息** | 新消息触发放行；**被拦的那条 + 新这条合并成同一轮**回复；`raw_logs` 无重复 user 行 |
| D6 | 拦截期间发管理员斜杠命令（`/stats` / `/history` 等） | **命令正常返回**（不受闸门影响） |
| D7 | 拦截期间等待 ≥ 1 分钟 | 后台代谢（pending drain / 空闲摘要 / `memory/` git commit）**照常**，无报错 |
| D8 | 探针 `gate_signal` 改成 `raise` → 聊天 1 轮 | **放行**（fail-open）+ 恰 1 条 ERROR；主链路正常 |
| D9 | 测完 → `gate_enabled: false` + 探针删除 → 重启 | 行为回到 A 组 |

---

## 5. E 组 —— 主动出站（挂钩 5）

> 探针 `poll_outbound()` 每 10 秒返回一条 `OutboundMessage(text="[probe] 出站测试")`（**`media` 必须为空**）。

| # | 操作 | 期望 |
| :--- | :--- | :--- |
| E1 | 静置 25 秒 | QQ 收到 **2 条** `[probe] 出站测试`，走正常私聊路由；日志无 ERROR |
| E2 | 出站瞬间同时发 1 条用户消息 | 两条消息**不互相吞**；`raw_logs` 中 user / assistant 行序正常 |
| E3 | 探针改成返回 `OutboundMessage(text="x", media=("a.png",))` | **整条被丢弃**（QQ 收不到）+ **恰 1 条** `mod_host: outbound media is reserved` WARNING |
| E4 | 检查 `raw_logs.jsonl` | 出站消息**不写入** `raw_logs`（出站不是对话轮次）；`handle_turn` **未被 mod 直接调用**（无异常堆栈） |

---

## 6. F 组 —— 第 9 挂钩（模型后端注册口，**默认不测**）

> 仅当后续 `model-backends` mod 立项后才测；本轮**不测**（`mod_host.backend` 保持 `""`）。
> 若误填非空值：预期 **1 条 WARNING + 回退默认构造**，主链路正常。

---

## 7. 收尾（必做）

1. **全部开关关回默认**：`mod_host.enabled=false` / `gate_enabled=false` / `inject_enabled=false` / `backend=""` / `async_worker.enabled=false`。
2. **删除探针**：`rm -rf mods/_probe config/mods/_probe.yaml`（**必须删干净**，否则 mod 会随代码推送）。
3. **重启网关** + 走一遍 A 组 A1 / A3 / A5 回归。
4. `git status --short`（主仓库）与第 0.0b 步基线 `diff` **无差异**；`memory/` 仓库无异常改动。
5. **回填结论**到 `PLAN.md` §4（**只写结论与指标，不贴原始对话内容**），格式：
   ```
   ### v0.2 B5.3 服务端实测（YYYY-MM-DD，服务端 agent）
   - A 组（关闭态）：✅/❌ 逐项结论
   - B 组（生命周期 + 调度）：✅/❌ + 实际 job 触发次数 / 线程数
   - C 组（注入）：✅/❌ + system_instruction 是否逐字节一致
   - D 组（闸门）：✅/❌ + 是否零提示 / msg_id 是否连续
   - E 组（出站）：✅/❌ + media 非空是否丢弃
   - 发现缺陷：逐条列（现象 + 复现步骤 + 日志片段脱敏），不自行改代码
   ```

---

## 8. 缺陷分级（回报时标注）

| 级别 | 定义 | 处置 |
| :--- | :--- | :--- |
| **P0** | 关闭态行为变更 / 主链路报错 / 消息丢失 / `raw_logs` 出现重复或空洞 `msg_id` / 密钥或 `rkey` 落盘 | **立即回滚到 `config.yaml.bak-b53` + 停测**，回报 L1 |
| **P1** | 挂钩未触发 / 触发次数不对 / 闸门误放行或误拦截 / 出站丢失 | 记录复现步骤，回报 L1 |
| **P2** | 日志级别或文案不符 / 多余 WARNING | 记录，回报 L1 |
| **P3** | 观感问题（措辞、节奏） | 记录，不阻塞 |

**统一纪律**：**服务端 agent 不得修改任何代码**（`app/`、`tests/`、`mods/` 源码）；只允许改 `config.yaml` 与临时探针文件，且测完必须还原。
