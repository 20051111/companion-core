# 服务端 agent 测试提示词（B5.3）

> **用法**：把本文件**整段**（从下面 `---` 之后开始）复制给服务端 agent 作为首条指令。服务端先 `git pull` 拿到本文件与 B5.3 代码（`c6902dd` + `fd09416`）。
> **L1 出具**：2026-12-12。**被测批次**：`PLAN.md` §10.2.14（B5.3 —— QQ 入口挂钩接线 + symlink 用例去依赖化）。**详细方案**：`deploy/server-test-plan-B5.3.md`（本提示词是执行摘要，冲突时以该文件为准）。

---

## 你的角色与硬边界

你是**服务端实测执行者**。你**只做观测与配置开关**，**绝对禁止修改任何代码**。

**允许**：读仓库任意文件；`git pull`；改 `config.yaml`；在 `mods/_probe/` 与 `config/mods/_probe.yaml` 建/改**临时探针**；启停 QQ 网关；查日志与 `memory/raw_logs.jsonl`（只读）；跑只读命令（`git status` / `grep` / `tasklist` / `Get-Process`）。

**禁止（违反即作废本次实测）**：
1. 改 `app/**`、`tests/**`、`mods/**` 既有文件、`requirements.txt`、`config.example.yaml`、`deploy/**`、`.gitignore`、任何 `.md` 规约；
2. `git commit` / `git push` / `git reset` / `git checkout --` / `git stash`；
3. 手工编辑 `memory/`（含 `raw_logs.jsonl`、`USER.md`、`SOUL.md`）与 `data/episodic.db`；
4. 改 `config.yaml` 里**除** `mod_host.*` / `async_worker.enabled` 以外的任何字段；
5. 起额外线程 / 守护进程 / 计划任务；装依赖；改防火墙或端口；
6. 把任何 API Key / token / QQ 号 / 原始对话内容写进报告。

**发现缺陷 → 记录 + 停止相关测试，回报。不要自行修。**

---

## 0. 前置（按顺序，缺一不可）

```bash
cd <服务端仓库根>            # 若不确定：git rev-parse --show-toplevel
git log --oneline -3         # 必须能看到 c6902dd（B5.3 代码）与 fd09416（文档同步）
git status --short > <仓库外>/b53_git_status_baseline.txt   # 存基线（A6 用），不要清理任何未跟踪项
```

**第 0 步即停条件**：`git status --short` 出现**已跟踪文件的改动**（` M ` / ` D ` 开头）→ 停下回报；**未跟踪项（`??`）属于服务器正常运行产物，原样不动**，只存基线。

0. **协议端健康（2026-12-12 新增，硬门禁）**：打开 WebUI `http://127.0.0.1:3080` 确认 **`loggedIn: true`** 且协议端**已稳定运行 ≥ 30 分钟**（当日无掉线记录）。**不满足 → 不开测**，先修登录态。
   - **铁律：禁止重启协议端**（每次重启都会消耗用户一次扫码；登录态丢失时自动登录必失败、WS 3001 会随即关闭，用户来不及扫码）。需要重启 → **停下回报，由用户操作**。
   - **根因不明时先只读诊断**（查 `data/qq_bot.log`、WebUI `/api/login-info`、`nt-protocol` 数据目录），**不得靠反复重启试错**。
1. **备份**：`cp config.yaml config.yaml.bak-b53`；`cd memory && git status --short && git commit -am "backup before B5.3" || true`（`memory/` 是独立仓库）。
2. **确认默认全关**（B5.3 **不需要任何新字段**，缺节也照常启动）：
   ```bash
   grep -n -A8 "^mod_host:" config.yaml || echo "无 mod_host 节（= 全默认关，正常）"
   grep -n -A3 "^async_worker:" config.yaml || echo "无 async_worker 节（= 全默认关，正常）"
   ```
   要求：`mod_host.enabled` / `gate_enabled` / `inject_enabled` 均为 `false`，`mod_host.backend` 为 `""`，`async_worker.enabled` 为 `false`。
3. **确认无其它 mod**：`ls config/mods/` —— 除 `*.example.yaml` 外**不得**有 `*.yaml`；有则先移到仓库外临时目录。
4. **冒烟**：按平时方式启动 QQ 网关（`启动QQ机器人.bat` 或服务化入口），发 1 条普通消息 → 正常回复；`data/qq_bot.log` 无 ERROR。

---

## 1. 探针 mod（唯一允许新建的文件）

`mods/_probe/__init__.py`：

```python
"""一次性实测探针：只写日志，不写 memory/ 与 data/，不起线程，不发消息（除 E 组）。"""
import logging
import os
import time

from app.mod_host import GateSignal, OutboundMessage

log = logging.getLogger("mods._probe")
MODE = os.environ.get("PROBE_MODE", "log")   # log | inject | gate_sleep | gate_awake | outbound | outbound_media | raise_start | raise_gate | job


def on_process_start():
    log.warning("PROBE on_process_start mode=%s", MODE)


def on_process_stop():
    log.warning("PROBE on_process_stop mode=%s", MODE)


def on_session_end():
    log.warning("PROBE on_session_end mode=%s", MODE)


def on_turn_start(turn):
    if MODE == "raise_start":
        raise RuntimeError("probe")
    log.warning("PROBE on_turn_start msg_ids=%s text_len=%d", turn.msg_ids, len(turn.text))


def on_turn_end(turn, reply):
    log.warning("PROBE on_turn_end msg_ids=%s reply_len=%d", turn.msg_ids, len(reply))


def dynamic_blocks(turn):
    if MODE != "inject":
        return ()
    return ("<probe>测试块</probe>",)


def gate_signal(turn):
    if MODE == "gate_sleep":
        return GateSignal(state="sleeping", wake_at=int(time.time()) + 3600)
    if MODE == "gate_awake":
        return GateSignal(state="awake")
    if MODE == "raise_gate":
        raise RuntimeError("probe")
    return None


def poll_outbound():
    if MODE == "outbound":
        return (OutboundMessage(text="[probe] 出站测试"),)
    if MODE == "outbound_media":
        return (OutboundMessage(text="[probe] media", media=("a.png",)),)
    return ()


def scheduled_jobs():
    if MODE == "job":
        return ((5.0, _job),)
    return ()


def _job():
    log.warning("PROBE job tick ts=%d", int(time.time()))
```

`config/mods/_probe.yaml`：

```yaml
enabled: true
module: mods._probe
```

**切换模式**：启动网关前设置环境变量 `PROBE_MODE`（Windows：`set PROBE_MODE=inject` 再启动；或临时改上面 `MODE = ...` 的默认值）。**每个模式测完必须重启网关。**

**日志查看**：`grep -n "PROBE\|mod_host\|mod scheduled\|Outbound message" data/qq_bot.log | tail -40`

---

## 2. 测试组（按顺序执行）

### A 组 —— 关闭态零行为变更（**最高优先级，必做**）

配置保持第 0 步的默认全关，**不建探针**。

| # | 操作 | 通过标准 |
| :--- | :--- | :--- |
| A1 | 连续聊天 **5 轮**（含 1 轮多气泡、1 轮长文本） | 每轮正常回复；无新增系统提示 / 多余消息 |
| A2 | 查 `data/qq_bot.log` | **无** `mod_host` 相关 ERROR / WARNING；无 `mod scheduled job` 行 |
| A3 | QQ 发 `/stats` | 与接线前**逐字一致**（**不得**出现 `pending` / `mod` 字样） |
| A4 | 查线程（任务管理器 / `Get-Process`） | **无** `companion-async-worker` 线程 |
| A5 | 正常停止网关 | 干净退出，无 traceback |
| A6 | `git status --short > <仓库外>/b53_after.txt; diff <仓库外>/b53_git_status_baseline.txt <仓库外>/b53_after.txt` | **逐行相同**（未跟踪项原样不动；已跟踪文件零改动） |

> **A 组任一项不通过 → 立即停止全部后续测试，恢复 `config.yaml.bak-b53`，回报 L1。**

### B 组 —— 生命周期 + 调度

配置：`mod_host.enabled: true`（其余仍关）→ 建探针 → `PROBE_MODE=log` 重启。

- **B1** 启动日志 **恰 1 条** `PROBE on_process_start`
- **B2** 聊天 2 轮 → 每轮 **1 条** `on_turn_start` + **1 条** `on_turn_end`（`reply_len > 0`），不多不少
- **B3** 正常停止 → **恰 1 条** `on_session_end` + **恰 1 条** `on_process_stop`
- **B4** 改 `async_worker.enabled: true`，`PROBE_MODE=job` 重启，静置 **20 秒** → `PROBE job tick` 出现 **3～4 次**；线程数**只多 1 个**（`companion-async-worker`）
- **B5** B4 运行中连续聊天 3 轮 → 回复正常，日志无「后台与主链路并发写 `raw_logs`」报错
- **B6** `PROBE_MODE=raise_start` 重启，聊天 1 轮 → **主链路正常回复**；日志**恰 1 条** `mod_host: mods._probe.on_turn_start failed` ERROR（带 traceback）
- **B7** `async_worker.enabled: false` + `PROBE_MODE=job` 重启 → **零** job；至多 **1 条** `mod scheduled jobs ignored` WARNING

### C 组 —— 动态区注入

配置：`mod_host.inject_enabled: true`，`PROBE_MODE=inject` 重启。

- **C1** 聊天 1 轮 → QQ 发 `/prompt` 看当轮 prompt：注入块在 **最新用户消息之前**、`<turn_context>` 之后；`<` `>` 已转义（`&lt;probe&gt;`）
- **C2** 同一 prompt 的 `system_instruction` 段 → 与 A 组**逐字节相同**（可 `git stash`？**不行** —— 改用：把该段文本与 A 组保存的副本 `diff`，A 组时先存一份到仓库外临时文件）
- **C3** 探针 `dynamic_blocks` 临时改成返回 6 个块 → 实际注入 **≤ 4 块**；单块超 2000 字符被截断
- **C4** `inject_enabled: false` 重启 → prompt 无注入块，输出与 A 组逐字节一致

### D 组 —— 推理闸门（**有行为改变**）

> ⚠️ 开启后会出现**已读不回**，这是**预期行为**。**测完必须把 `gate_enabled` 关回 `false`。**

配置：`mod_host.gate_enabled: true`。

- **D1** `PROBE_MODE=gate_sleep` 重启，聊天 1 轮 → **QQ 零回复、零系统提示**（不得出现「我睡了」之类自动话术）；日志无 ERROR
- **D2** 查 `memory/raw_logs.jsonl` → **user 行已落盘**（消息不丢）；**无**对应 assistant 行
- **D3** QQ 发 `/stats` → 仍与 A3 **逐字一致**（**不得**新增 pending 行）
- **D4** `PROBE_MODE=gate_awake` 重启，聊天 1 轮 → 正常回复；`raw_logs` 中该轮 user 行**只有 1 条**
- **D5** `gate_sleep` 拦 1 轮 → 改 `gate_awake` 重启并**立刻发 1 条新消息** → 被拦那条 + 新这条**合并成同一轮**回复；`raw_logs` **无重复 user 行**，`msg_id` 连续无洞
- **D6** 拦截期间发管理员命令（`/stats` / `/history`）→ **正常返回**
- **D7** 拦截期间等 ≥ 1 分钟 → 后台代谢照常，日志无报错
- **D8** `PROBE_MODE=raise_gate` 重启，聊天 1 轮 → **放行**（fail-open）+ 恰 1 条 ERROR，主链路正常
- **D9** 关回 `gate_enabled: false` + 删探针 + 重启 → 行为回到 A 组

### E 组 —— 主动出站

配置：`mod_host.enabled: true`（`inject_enabled` / `gate_enabled` 保持 `false`）。

- **E1** `PROBE_MODE=outbound` 重启，静置 **25 秒** → QQ 收到 **2 条** `[probe] 出站测试`，走正常私聊路由；日志无 ERROR
- **E2** 出站瞬间同时发 1 条用户消息 → 两条消息**不互相吞**；`raw_logs` 行序正常
- **E3** `PROBE_MODE=outbound_media` 重启，静置 15 秒 → QQ **收不到**；**恰 1 条** `mod_host: outbound media is reserved` 或 `Outbound message rejected` WARNING
- **E4** 查 `raw_logs.jsonl` → 出站消息**不写入**（出站不是对话轮次）；日志无「mod 直接调 `handle_turn`」异常

### F 组 —— 不测

第 9 挂钩（`mod_host.backend`）本轮**不测**，保持 `""`。

---

## 3. 收尾（必做）

1. 全部开关关回默认：`mod_host.enabled=false` / `gate_enabled=false` / `inject_enabled=false` / `backend=""` / `async_worker.enabled=false`
2. **删干净探针**：`rm -rf mods/_probe config/mods/_probe.yaml`
3. 重启网关，回归 **A1 / A3 / A5**
4. `diff <仓库外>/b53_git_status_baseline.txt <(git status --short)` → **无差异**（主仓库）；`memory/` 仓库无异常改动
5. 恢复配置：`cp config.yaml.bak-b53 config.yaml`（确认与备份一致后再删备份，或保留备份由用户决定）

---

## 4. 报告格式（交回给用户转 L1）

```markdown
## B5.3 服务端实测报告（YYYY-MM-DD，执行者：服务端 agent）
- 环境：commit <hash>；Python <ver>；QQ 网关启动方式 <...>
- A 组（关闭态）：A1 ✅/❌ … A6 ✅/❌
- B 组（生命周期+调度）：B1～B7 逐项；实测 job 触发次数 = N；线程数 = N
- C 组（注入）：C1～C4；system_instruction 是否逐字节一致 = 是/否
- D 组（闸门）：D1～D9；是否零提示 = 是/否；msg_id 是否连续无洞 = 是/否
- E 组（出站）：E1～E4；media 非空是否丢弃 = 是/否
- 缺陷清单：级别(P0/P1/P2/P3) + 现象 + 复现步骤 + 脱敏日志片段
- 收尾确认：开关已关回 / 探针已删 / git status 为空 / 配置已还原
```

**报告里禁止出现**：API Key、token、QQ 号、原始对话内容（只写指标与结论）。

**缺陷分级**：
- **P0**：关闭态行为变更 / 主链路报错 / 消息丢失 / `raw_logs` 出现重复或空洞 `msg_id` / 密钥落盘 → **立即回滚 `config.yaml.bak-b53` + 停测**
- **P1**：挂钩未触发 / 触发次数不对 / 闸门误放行或误拦截 / 出站丢失
- **P2**：日志级别或文案不符 / 多余 WARNING
- **P3**：观感问题（措辞、节奏），不阻塞

---

## 5. 遇到这些情况立刻停下回报，不要继续

- A 组任一项不通过
- 需要改 `app/**` / `tests/**` / 既有 `mods/**` 才能继续
- 主链路报错、`raw_logs` 出现重复或空洞 `msg_id`、消息丢失
- `git status --short` 的**已跟踪文件**出现你没改过的改动
- 协议端掉线 / 登录态异常（**不要重启协议端**，记录时间点与日志后回报，等用户处理）
- 任何你不确定是否会破坏生产数据的操作
