# 断点日志 · Mod 开发线 · 2026-12-12 21:00

> ## ⚠️ 已废弃 · 不可执行
> **本文件描述的四个初代 mod（`human_state` / `mood_state` / `ambient_context` / `heartbeat_mind`）已于 2026-12-14 从仓库删除**，其源码、测试与 `config/mods/*.example.yaml` 声明模板均不再存在。
> 文中所有 `cp config/mods/<name>.example.yaml …`、开关组合、`modsdata/<name>/…` 观测步骤**均不可执行**，仅作历史记录（代码可从 Git 历史追溯）。
> 当前有效的 Mod 清单与开发顺序见 `mods/MODLIST.md` / `mods/DEV_ORDER.md`。

> **给接手人**：读完这一页就能继续。所有结论都以主仓库当前状态为准（HEAD `dc3bd50`），不依赖任何会话记忆。
> **层级自判**：新会话默认 L1。要继续施工就按 `~/.pi/agent/AGENTS.md` 三层流水线拉 L2；要实测就按 §5 手动开。

---

## 1. 一句话现状

**v0.3 C0 内核地基 + 4 个标杆 mod（两批）已全部合入主仓库，全部默认关闭，`<verify_cmd>` 1709 passed / 0 skipped。** 主仓库工作区干净，无沙箱、无流水线残留。**没有任何 mod 在真实对话里跑过**——下一步是实测校准，不是继续写代码。

| 提交 | 内容 |
| :--- | :--- |
| `7324135` | docs: MODLIST 阻塞状态同步 |
| `da4eeeb` | feat: **M1–M4 标杆 mod 首批**（human_state / mood_state / ambient_context / heartbeat_mind） |
| `d2c73e6` | feat: **v0.3 C0 双版本地基**（capability 协商 + `chat_rich()` 并列契约 + mod `requires`/`optional`）—— **另一会话拉的线** |
| `9df7a18` | docs: C0 验收同步 |
| `7cc0817` | feat: **M4-R 心跳重做**（点子池 + 模型自评分 + 分数线）+ 宿主后台模型口 + 四 mod 参数外置 + 椒江坐标 + 0–8 作息 |
| `dc3bd50` | docs: M4-R 验收同步（**HEAD**） |

`main` **没有配置上游分支**，从未 push。要备份先 `git remote add origin <url>` 再推。

---

## 2. 四个 mod 各做什么（表现层面）

| mod | 目录 | 行为 | 用到的挂钩 |
| :--- | :--- | :--- | :--- |
| **human_state** | `mods/human_state/` | 判清醒 / 疲惫 / 已入睡。只有"已入睡"会拦下主模型（消息照常落盘，等你下一条一起回）。判入睡 = 本地时刻在睡眠时段（默认 0–8 点）**且**本条消息之前已静默 ≥ 90 分钟 | 生命周期 · 闸门 |
| **mood_state** | `mods/mood_state/` | 从回复长度、消息间隔、消息密度算两个 0–100 值（活力 / 黏人度），带衰减，每轮注入一句客观状态 | 生命周期 · 注入 |
| **ambient_context** | `mods/ambient_context/` | Open-Meteo 天气（坐标默认**台州椒江 28.68/121.44**）+ 周末 / 2026 法定节假日 + 深夜活跃暗线；每轮最多注入一块 | 注入 · 调度 |
| **heartbeat_mind** | `mods/heartbeat_mind/` | 每 30 分钟把材料喂给后台模型，一次要 ≥ 5 个"主动开口的点子"，每个带 **0–10 自评分 + 理由**。mod 只按分数放行：**≥ 7 的最高分者出站**（两次至少隔 6 小时）；< 7 的留池，下次告诉模型"这些方向试过了，换方向"；不够 5 条 / 理由空 / 格式错 → 本轮放弃；**没借到模型 → 完全沉默** | 出站 · 调度 |

**心跳发出的仍是"提示句"**（`[heartbeat] ……（msg N）`），经协调层 `submit()` 进入对话，**最终回复由主模型写**。

---

## 3. 开关与参数（用户手动调）

### 3.1 开关（三处都要动）

```yaml
# config.yaml —— 加这一节（现在没有，全靠默认关闭）
mod_host:
  enabled: true
  gate_enabled: true        # human_state 需要
  inject_enabled: true      # mood_state / ambient_context 需要
async_worker:
  enabled: true             # ambient_context 刷新 / heartbeat_mind 寻思需要
```

```bash
# 声明文件：从模板复制，改 enabled: true
cp config/mods/heartbeat_mind.example.yaml config/mods/heartbeat_mind.yaml
```

| mod | 需要的开关 |
| :--- | :--- |
| human_state | `mod_host.enabled` + `gate_enabled` |
| mood_state | `mod_host.enabled` + `inject_enabled` |
| ambient_context | `mod_host.enabled` + `inject_enabled` + `async_worker.enabled` |
| heartbeat_mind | `mod_host.enabled` + `async_worker.enabled`；**另需 `purify_backend` 已配 agy**（本机已配，见 `config.yaml:68`） |

### 3.2 参数文件（首次启动自动生成，带中文注释）

位置 `modsdata/<name>/params.yaml`。改完**重启生效**，不热重载。写错不崩：未知键忽略 + WARNING，类型 / 范围不符回退默认。gitignored、进快照、**禁存密钥**。

| 文件 | 键（默认值） |
| :--- | :--- |
| `heartbeat_mind/params.yaml` | `scan_interval_sec`(1800) · `silence_threshold_sec`(1800) · `recent_n`(8) · `min_brainstorm_gap_sec`(1800) · **`min_ideas`(5)** · **`send_threshold`(7)** · `min_outbound_gap_sec`(21600) · `max_pool_size`(50) · `idea_ttl_sec`(604800) · `max_text_chars`(120) · `time_mention_max_age_sec`(43200) |
| `human_state/params.yaml` | `sleep_start_hour`(0) · `sleep_end_hour`(8) · `late_night_start_hour`(0) · `late_night_end_hour`(6) · `silence_threshold_sec`(5400) |
| `ambient_context/params.yaml` | `lat`(28.68) · `lon`(121.44) · `weather_ttl_sec`(900) · `weather_timeout_sec`(10) · `late_night_start_hour`(0) · `late_night_end_hour`(5) · `max_block_chars`(300) |
| `mood_state/params.yaml` | 16 个 int 键（`initial_energy` 50 / `initial_clingy` 20 / `min_value` / `max_value` / 两个半衰期 / `long_gap_sec` / `burst_threshold` / 各 step 与 chars），默认值未改 |

### 3.3 运行态数据（都在 `modsdata/`，主仓库忽略）

| 文件 | 内容 | 损坏时 |
| :--- | :--- | :--- |
| `heartbeat_mind/ideas.json` | 点子池：`idea_id` / `direction` / `text` / `score` / `reason` / `anchor_msg_id` / `state`(shelved·sent·expired) / `created_at` / `sent_at` | 当空池重建 |
| `human_state/state.json` | 当前作息状态 | 可从 `raw_logs` 重算 |
| `mood_state/state.json` | energy / clingy | 从初值重建 |
| `ambient_context/weather.json` | 天气缓存（已写 `snapshot_exclude`） | 重新拉取 |

---

## 4. 下一步（按优先级）

### ① 实测校准心跳（**唯一待办，其余都是可选项**）

1. 本机 CLI 先开 `heartbeat_mind`（§3.1），跑 1–2 天。
2. 看 `modsdata/heartbeat_mind/ideas.json` 里模型实际打的分数分布：
   - 几乎全 ≥ 8 → 锚定没压住，`send_threshold` 调到 8 或 9
   - 全 ≤ 4、一直不吭声 → 调到 6
3. 看它主动开口的**时机**是否烦人、`text` 是否客观（不该出现"你是不是""我觉得你"这类句式）。
4. 满意后再上服务端；上服务端后**保持默认关闭、逐个开**（`mods/AGENTS.md` §3 纪律）。

**心跳要花 token**：每 30 分钟一次 `fast_worker_a`（当前 `gemini-4-neon-medium`，走 agy，thinking 关）。想省就调大 `scan_interval_sec`。

### ② 其余三个 mod 的实测

- `human_state`：观察两三个晚上，看 0–8 点 + 90 分钟静默的判定合不合作息。
- `ambient_context`：看天气块是否每轮都刷（应该最多一块、≤ 300 字）；日志里 `mod_host: background client unavailable` 之类 WARNING 不该出现。
- `mood_state`：看注入的 `<mood_momentum>` 是否让语气变化自然。

### ③ 上服务端

`git pull` 后**什么都不开**先聊几句确认正常，再按 ① 的结论逐个开。服务端 `config.yaml` 同样要加 `mod_host` / `async_worker` 节。

### ④ 可选的后续立项（都不急）

| 项 | 说明 |
| :--- | :--- |
| 池 A 其余 9 个 mod | `MODLIST.md` §1；`subtext-radar` / `routine-keeper` / `shared-shelf` 零授权可做；`sleep-consolidation` 依赖 `human_state` + 写权限；`web-surfer` 要批网络白名单 |
| 池 B 4 个 | 等 v0.3 C1–C4'（出站媒体管道 + 第 10 挂钩） |
| mod 公共模块 | 第 5、6 个 mod 开工时若又复制 `store.py` / 只读取数，抽 `mods/_common/`；**现在不封装**（用户已确认） |
| v0.3 C1–C4' | 内核多模态批次，见 `PLAN.md` §11.8 |

---

## 5. 接手人必知的 7 个事实

1. **代码标识符是下划线**：目录 / 声明文件 / 模块名 = `human_state`；文档里的 `human-state` 是规划名。宿主 `app/mod_host.py` 的 `_MODULE` 正则拒绝连字符。**新 mod 直接用下划线命名。**
2. **mod 拿不到 `host`**：宿主对 mod 的调用全部无参，`MOD_SPEC.md` §3.4 列的 `host.*` API 在 mod 侧不可达。只读内核数据 = 自己只读 `raw_logs.jsonl` + 以 `mode=ro` 打开 `episodic.db` 取 `active_cursor_id`（仅 SELECT）。自有存储 = 直接写 `modsdata/<name>/`。
3. **要用模型走"后台模型口"**：mod 声明 `BACKGROUND_JSON_SCHEMA` / `BACKGROUND_RESULT_KEY` / `BACKGROUND_TAIL` + `bind_background_client(client)`，宿主加载后注入一个现造的 `AgyCliClient`。**必须容忍 `None`**。注意 `AgyCliClient.chat()` 已按 `result_key` 解包，拿到的是数组不是整个对象。详见 `MOD_SPEC.md` §3.4。
4. **参数不放声明文件**：`config/mods/<name>.yaml` 字段集由宿主严格校验（`enabled` / `module` / `snapshot_exclude` / `requires` / `optional`），多一个键整个 mod 拒绝加载。运行态参数一律 `modsdata/<name>/params.yaml`。
5. **闸门时序**：宿主先落盘 user 行再问闸门，所以 `human_state` 判静默时**排除本批消息**，否则静默恒为 0 永不入睡。
6. **打分锚定在提示词里**（`mods/heartbeat_mind/prompting.py::IDEA_SYSTEM_INSTRUCTION`）：10/7/5/3/1 五档 + "大多数点子应 3–5 分，≥ 7 须在 reason 指出材料里的具体条目"。调分数线之前先看是不是提示词需要改。
7. **测试环境全局封网**（`tests/conftest.py` 拦 socket），模型一律 `FakeClient` 注入。**真实效果只有实测知道。**

---

## 6. 关键文件索引

| 要看什么 | 去哪 |
| :--- | :--- |
| M4-R 规格（宿主后台模型口 / 点子池 / 参数外置 / 15 条验收断言） | `PLAN.md` §11.10.2（含 I. 施工结果） |
| M1–M4 首批规格 | `PLAN.md` §11.10.1（含 G. 施工结果） |
| C0 内核规格 | `PLAN.md` §11.13 |
| mod 铁律 / 五问判定 | `mods/AGENTS.md` |
| mod 接口签名 / 后台模型口 / 参数外置约定 | `mods/MOD_SPEC.md` §3.2–§3.5 |
| 施工顺序 / 池 A 池 B / 阻塞状态 | `mods/MODLIST.md` |
| 宿主实现 | `app/mod_host.py`（`background_client()` 在 L278 附近） |
| 心跳提示词 | `mods/heartbeat_mind/prompting.py` |
| 协调层出站 / 闸门时序 | `app/session.py` |
| 服务端实测流程（B5.3 的，可参照） | `deploy/server-test-plan-B5.3.md` |

---

## 7. 流水线经验（给下次拉 L2 的 L1）

- **单仓库单 L2**。本线运行期间另一会话拉了 C0（`L1-20261212-174519-C0`），白名单不相交没撞车，但合并时要注意基线同步。拉起前按 `pipeline.md` §4.1 四项自检。
- **循环型看门狗在这台机器上两次都没跑完**（超时无报告）。改用**纯定时器**子代理（只 `sleep 28` × N 然后回一行字），检查由 L1 自己用短命令做，可靠得多。
- **L3 第一轮倾向裸吞异常**（`except: pass`），K 组和 H 组各因此返工一次。写任务单时明说"吞异常必须留 ERROR 日志"。
- **relay 并发上限 3**。4 个 L3 同时打会触发 concurrency limit，L2 会自己降到 2 并发；拆单时直接按 ≤ 3 并发排。
- relay 偶发 `UNSTABLE` / overloaded，原通道重试即可，不要切订阅。
- `PLAN.md` 是 gitignored 内部文档，**沙箱里不会自动有**，拉 L2 前要 `cp` 进去；L2 回填后只把新增小节搬回主仓库，不要整文件覆盖（别的线可能也在写）。

---

## 8. 用户已拍板的口径（不要再问）

| # | 决策 |
| :--- | :--- |
| 1 | 标杆只做 4 个，不追求 17 个全量 |
| 2 | 天气 API = Open-Meteo（免密钥 / 非商业免费 / 零新依赖），域名硬编码白名单 |
| 3 | 打分由模型在生成点子时自评，**mod 只读分数做纯规则放行**；不自建打分调用 |
| 4 | 分数线 7、点子下限 5（可调） |
| 5 | 坐标台州椒江 28.68 / 121.44 |
| 6 | 作息十二点睡八点醒（0–8 点） |
| 7 | 参数全部可手动调，走 `params.yaml` |
| 8 | **mod 不封装**，等第 5、6 个 mod 时看是否抽 `mods/_common/` |
| 9 | 第 9 挂钩（模型后端注册口）本轮不覆盖，留 `model-backends` 立项 |
