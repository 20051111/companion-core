# Mod 关联内核改造总表（mods/CORE_CHANGES.md）

> **定位**：统一汇总与盘点所有 Mod 为实现设计表现所提出的**内核 / 宿主侧改造要求**，并与 `PLAN.md` 的已完成项及 v0.3 规划严格对齐。  
> **排期拍板（2026-12-14 用户拍板）**：本表全部未完成的 Mod 底座与内核改进项，统一归入 `PLAN.md` **v0.3 最后阶段（批次 C6：Mod 底座收口）** 实施（排在 C4' 出站媒体管道之后）；已被 v0.3 既有批次（C3 / C4'）覆盖的主干能力不再重复立项。  
> **双层登记标准**：凡需要内核配合改造的 Mod，须同时在自身目录建立 `mods/<name>/CORE_CHANGES.md` 并在本表登记；内核改造一律单独立项施工，严禁在 Mod 施工批次里修改 `app/`；所有改造在 Mod 关闭态必须保持**零行为变更**。

---

## 一、与 `PLAN.md` 现状及 v0.3 规划核对总表（CC-01 ～ CC-11）

> 基线核查时点：v0.2（B1–B5.3）+ v0.3 C0（能力协商）+ 第 11 挂钩（`Peer` 协作口）**已完成**；v0.3 待施工批次为 **C1 → C2a → C2b → C2c → C3 → C4' → C6（本表收口）→ C5**。
>
> **状态同步（2026-12-24 核实）**：C6a（CC-01 / 03 / 06 / 07 / 11）、C6b（CC-02 / 04 / 05）、**C6c（CC-08，`0014103` + `a3f6e64`）与 C6d（CC-09，`a3918a3` + `e1cb1c4`）已全部合入 `main`**，下表「现状核查」列已按代码事实更新。

### 1.1 排入 v0.3 末期 · **C6a（后台调度与 `fast_worker` 底座 + 通用 `/指令` 口）**

| 编号 | 改造项 | 依赖方 Mod | 现状核查 | 目标表现概要 |
| :--- | :--- | :--- | :--- | :--- |
| **CC-01** | 后台调度期间 Mod 间状态快照实时刷新 | `sleep_rhythm`、`mood_climate`、`mind_spark`、`night_digest` | ✅ **已完成（C6a，`4a285a2`）**：`app/mod_state.py`；`tests/test_c6a_state_refresh.py` | 后台定时任务更新状态后，其它 Mod 可立即读到最新 `exposed_state()`，不等待下一轮主对话结束 |
| **CC-03** | 统一的显式管理员 `/指令` Mod 分发口 | 全部周期/条件触发类 Mod（`sleep_rhythm`、`mood_climate`、`mind_spark`、`weather_sense`、`life_calendar`、`night_digest`、`routine_keeper`、`web_surfer` 等） | ✅ **已完成（C6a，`1418ffc`）**：`app/commands.py` + `app/mod_command_state.py`（宿主分配 owner、鉴权先于回调、失败隔离）；`tests/test_c6a_commands.py` 等 | 在内核管理员命令层提供统一的 Mod 子命令注册与受控分发口，供用户在 QQ / CLI 侧直接查看各 Mod 运行状态、跳过周期/冷却立即触发、模拟条件或管理清单，大幅减少调试等待时间；仅管理员生效、零干扰普通对话 |
| **CC-06** | `fast_worker` 后台模型口支持动态 Schema 与返回 `dict` 对象 | `night_digest`、`mood_climate`、`mind_spark`、`routine_keeper`、`web_surfer` | ✅ **已完成（C6a，`fc8f1f9`）**：`app/mod_fast_tasks.py` + `app/agy_schema.py`（动态 Schema / JSON `dict` 解包，兼容旧静态 Schema）；`tests/test_c6a_dynamic_schema.py` | 允许按动态任务卡组合传入合法 Schema，并放宽 `result_key` 解包支持 JSON `dict` 对象，兼容既有静态 Schema |
| **CC-07** | `fast_worker` 独立串行队列与轻量定时调度解耦 | 全部使用后台模型的 Mod 及内核提纯/摘要 | ✅ **已完成（C6a，`b793907` / `2e2bb23`）**：`app/fast_worker_queue.py`（进程级串行优先级队列 + 协作式超时 + agy 全局互斥）；`tests/test_c6a_fast_worker_queue.py` / `test_c6a_agy_serialization.py` | 将耗时 `agy` 调用剥离出轻量定时循环，纳入独立串行队列（全局串行防并发踩文件、支持高优先级与排队不丢弃、单次超时隔离），不阻塞作息切换与分钟级提醒，修正阻塞后连环追赶毛刺 |
| **CC-11** | 宿主动态规则匹配总线（第 12 挂钩：Rule Matcher） | `weather_sense`、`life_calendar`、`shared_shelf`、`web_surfer`、`link_reader`、`routine_keeper`、`mind_spark`、`sleep_rhythm`（8 个 Mod 共用） | ✅ **已完成（C6a，`6dead71` / `4cd107e` / `4a285a2`）**：`app/rule_matcher.py` + `app/rule_patterns.py`（注册 / 热更新 / 字面安全转义 / 正则安全校验 / 单次扫描 / `carry_turns` 顺延 / 关闭注销 / `/match test` 透视）；`tests/test_c6a_rule_*.py` | 宿主提供统一的动态规则注册/热更新与安全匹配引擎：内核绝不硬编码业务词表，普通词表自动字面安全转义（防 LLM 吐出特殊字符炸正则）、自定义正则安全校验防 ReDoS；前台单次扫描当轮消息并统一维护 `carry_turns` 追问顺延，后台多条历史按需复用同一引擎；配合 CC-03 提供 `/match test` 全局命中透视，Mod 关闭自动注销规则 |

### 1.2 排入 v0.3 末期 · **C6b（宿主主动触发主模型回合统一机制）**

| 编号 | 改造项 | 依赖方 Mod | 现状核查 | 目标表现概要 |
| :--- | :--- | :--- | :--- | :--- |
| **CC-02** | 醒来“到点自动补课回合”（主动冲刷 `pending_inbox`） | `sleep_rhythm` | ✅ **已完成（C6b Stage 1–3，`a1d66f0` / `ecae69a` / `383cebf`）**：宿主主动触发补课回合、积压时间线、期间新消息排队不丢不乱序；`tests/test_c6b_catchup_receipt.py` / `test_c6b_pending_*.py` | 切入 `WAKING_UP` 且有离线积压时，由宿主主动触发一次补课回合，打包带时间戳与道别上下文的时间线交主模型一次性连贯回应并推送各端，不重复落盘 user 行，处理好补课期间新消息排队 |
| **CC-04** | 正规“主动开口回合（Proactive Turn）”通道 | `mind_spark`、`routine_keeper` | ✅ **已完成（C6b Stage 2，`ecae69a`）**：Mod 递交内部念头 → 主模型生成 → 清洗拆条 → 正式落 assistant 行并分发；`tests/test_c6b_execution.py` / `test_c6b_dispatch.py` | Mod 只递交内部念头/提醒简报（仅当次生效的临时动态提示，绝不伪造 user 行、不进静态头），由主模型按完整人设与真实双边语境生成发言，经统一清洗拆条后正式记为 AI 主动发言记录并分发至当前活跃聊天端；支持独立复用、互不耦合 |
| **CC-05** | 主动出站“文字 + 可选媒体附件”包裹与表达层挂载位 | `mind_spark` | ✅ **已完成（C4' `81cefc2` 主干 + C6b Stage 2 `ecae69a` 对接）**：主动开口回合复用 C4' 出站包裹（文字 + 可选媒体槽，当前附件恒为空）并透传场景性质标记；`tests/test_c6b_envelope.py` | C6b 的主动开口回合直接对接复用 C4' 的出站包裹形态（当前附件恒为空、全走纯文字），并透传场景性质标记供未来表达型 Mod 挂载 |

### 1.3 排入 v0.3 末期 · **C6c（受控联网探索通道）与 C6d（内核记忆卫生收尾）**

| 编号 | 改造项 | 来源 / 依赖方 | 现状核查 | 目标表现概要 |
| :--- | :--- | :--- | :--- | :--- |
| **CC-08** | 受控的带联网搜索后台探索通道 | `link_reader`、`web_surfer`（`[规划中 / 暂搁置，未实装]`） | ✅ **已完成（C6c，`0014103` + `a3f6e64` + `2e4cb1b`）**：`app/net_explore.py` + `mod_host.net_explore_client`（审批唯一来源为 `config/mods/<name>.yaml` 的 `network` 键；`url_body` 已改为宿主受控只读 HTTP(S) 抓取 + certifi CA 回退） | 在维持其它 Mod 默认禁网隔离的前提下，为显式获批联网权限的 Mod 提供受控的后台联网搜索/正文抓取能力（频次/超时保护、强防 Prompt Injection），纳入 CC-07 低优先级串行执行 |
| **CC-09** | 提纯源头剔除玩笑愿望 + 过期记忆安全归档 | 原 `memory_extractor`（已移出 Mod 清单转归内核） | ✅ **已完成（C6d，`a3918a3` + `e1cb1c4`）**：`app/prompts.py` 区分事实与玩笑 + `app/store.py` / `app/memory_pager.py` / `app/retrieval.py` 过期记忆归档与召回隔离（默认关）；`tests/test_c6d_purify_contract.py` + `tests/test_c6d_memory_hygiene.py` | ① 在内核 `PURIFY_INSTRUCTION` 源头显式区分客观事实与玩笑/假设/随口愿望；② 在内核记忆库层补齐安全可控的过期/失效记忆归档或覆盖机制 |

### 1.4 已被 v0.3 既有批次覆盖 + 远期留白

| 编号 | 改造项 | 来源 Mod | 对齐核查结论 |
| :--- | :--- | :--- | :--- |
| **CC-10** | `link_reader` 视频多模态代读口与可选实时速读通道 | `link_reader` | 🟡 **主干已被 v0.3 C3 + C4' 覆盖**（C3 已裁决代读时序方案丙“当轮挂起 + 20s 超时降级”与 `descriptions.jsonl`；C4' 落地第 10 挂钩 `describe` 服务口）。仅“超长文档是否单配秒级直连速读模型”留白，待 v0.3 实测体验后再定 |

---

## 二、分 Mod 专属改造文档索引

- `sleep_rhythm`：[sleep_rhythm/CORE_CHANGES.md](./sleep_rhythm/CORE_CHANGES.md)（CC-01 / CC-02 / CC-03 / CC-11）
- `mood_climate`：[mood_climate/CORE_CHANGES.md](./mood_climate/CORE_CHANGES.md)（CC-01 / CC-06 / CC-07）
- `mind_spark`：[mind_spark/CORE_CHANGES.md](./mind_spark/CORE_CHANGES.md)（CC-01 / CC-04 / CC-05 / CC-06 / CC-07 / CC-11）
- `night_digest`：[night_digest/CORE_CHANGES.md](./night_digest/CORE_CHANGES.md)（CC-01 / CC-06 / CC-07）
- `routine_keeper`：[routine_keeper/CORE_CHANGES.md](./routine_keeper/CORE_CHANGES.md)（CC-03 / CC-04 / CC-06 / CC-07 / CC-11）
- `web_surfer`（`[规划中 / 暂搁置，未实装]`）：[web_surfer/CORE_CHANGES.md](./web_surfer/CORE_CHANGES.md)（CC-06 / CC-07 / CC-08 / CC-11）
- `link_reader`：[link_reader/CORE_CHANGES.md](./link_reader/CORE_CHANGES.md)（CC-10 / CC-11，衔接 v0.3 C3 / C4'）
- **仅复用公共 CC-11 规则匹配总线（及可选 CC-03 调试口，无专属业务内核改造）**：`weather_sense`、`life_calendar`、`shared_shelf`；
- **已移出 v0.3.1 发行版**：`emoji_tone`（原零内核改造 Mod，源码与模板已移出）。
