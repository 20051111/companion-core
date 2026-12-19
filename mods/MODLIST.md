# Mod 总清单与施工顺序（mods/MODLIST.md）

> **v1.0 重构定稿（2026-12-14，合并取代原 `ROADMAP.md`）。**  
> **权威分工**：本文件是新一代 **11 个定稿 Mod** 的唯一总清单与产品梯队入口；**实际开发先后、宿主前置 Gate 与分阶段交付顺序以 [DEV_ORDER.md](./DEV_ORDER.md) 为准**。单个 Mod 的行为设计、跨 Mod 联动与内核改造要求详见各自目录下的 `DESIGN.md` / `LINKAGE.md` / `CORE_CHANGES.md`，全局盘点见 [MOD_LINKAGE.md](./MOD_LINKAGE.md) 与 [CORE_CHANGES.md](./CORE_CHANGES.md)。
> **旧实现已删除**：v0.2 末期验证宿主用的 4 个初代标杆（`human_state` / `mood_state` / `ambient_context` / `heartbeat_mind`）已于 2026-12-14 **从仓库删除**（源码 / 测试 / `config/mods/*.example.yaml` 声明模板均不再存在），**可从 Git 历史追溯**；新一代 Mod 按本清单重构落地。  
> **命名与授权**：目录名与标识符一律全小写下划线；排序 ≠ 授权，每个 Mod 施工仍须 L1 单独立项（白名单、网络出口、快照定级逐一确认）。

---

## 一、新一代定稿 Mod 全家福（11 个，按施工梯队分层）

> **内核底座前置说明**：新一代 Mod 的完整体验依赖登记在 [CORE_CHANGES.md](./CORE_CHANGES.md) 的内核改造项（已统一排入 `PLAN.md` **v0.3 末期批次 C6**）。其中零内核依赖的轻量 Mod 可随时先开工，其余在 C6 对应子批落地后按梯队铺开。

### 第一梯队：无专属业务内核改造，轻装优先落地（3 个）

| 序 | Mod | 核心定位 | 内核前置 | 专属文档 |
| :--- | :--- | :--- | :--- | :--- |
| 1 | **`weather_sense`** | 纯规则零 LLM 异常气象感知（断崖温差/体感背离/恶劣降水/久阴骤晴）+ 按需问天气 | C6a 公共口（CC-03 / CC-11 规则匹配）+ 天气 API 白名单 | [DESIGN](./weather_sense/DESIGN.md) · [LINKAGE](./weather_sense/LINKAGE.md) |
| 2 | **`emoji_tone`** | 动态区灵活调控 Emoji 频率/风格/黑名单（不改 `SOUL.md`，可随情绪退回纯文字） | 无（可选 CC-03 调试口） | [DESIGN](./emoji_tone/DESIGN.md) · [LINKAGE](./emoji_tone/LINKAGE.md) |
| 3 | **`life_calendar`** · ✅ 已交付（A + B） | 法定节假日与调休补班 + 个人重大事件与纪念日（三段式时间感，手动清单独立可用）。**M3-A 已交付，验收提交号 Stage 1 `54c56c9b` / Stage 2 `37967b0b`（历史记录保留）；M8-B 夜间自动提取与行程改期/取消回传代码已交付（`527989d7` / `aad4ffea`），生产自动挂卡已由宿主 `927db78` 的通用钩子 `_bind_digest_cards` 接通（`on_night_digest_done` 回传同时在位），真实节奏联调未跑** | C6a 公共口（CC-03 / CC-11 规则匹配；自动提取运行期仍需 `night_digest` 与本 Mod 同时启用，挂卡由宿主自动完成） | [DESIGN](./life_calendar/DESIGN.md) · [LINKAGE](./life_calendar/LINKAGE.md) |

### 第二梯队：活人感核心底座与夜间大脑（需 v0.3 末期 C6a / C6b，4 个）

| 序 | Mod | 核心定位 | 内核前置 | 专属文档 |
| :--- | :--- | :--- | :--- | :--- |
| 4 | **`sleep_rhythm`** · ✅ 已交付 | 围绕睡眠周期的在场节律、睡前收敛、底线果断下线、醒来到点通读补课。**M4 已交付，验收提交号 `5ebad370`** | C6a（CC-01/03/11）+ C6b（CC-02） | [DESIGN](./sleep_rhythm/DESIGN.md) · [LINKAGE](./sleep_rhythm/LINKAGE.md) · [CORE](./sleep_rhythm/CORE_CHANGES.md) |
| 5 | **`mood_climate`** | 双轴情绪气候（心情 + 社交自尊心粘人度），坦诚克制、隔夜留有余温 | C6a（CC-01/03/06/07） | [DESIGN](./mood_climate/DESIGN.md) · [LINKAGE](./mood_climate/LINKAGE.md) · [CORE](./mood_climate/CORE_CHANGES.md) |
| 6 | **`mind_spark`** · ✅ C7d 代码已交付（命令层接线待补） | 短期挂念回响 + 统一外部引信枢纽 + 四道活人滤网 + 不回无下一条 + 专属早晚安；**C7d：只读宿主近期硬事实（`c7.upcoming_facts`）的临界窗口提醒，Mod 侧载体，内核不实现提醒逻辑** | C6a（CC-01/03/06/07/11）+ C6b（CC-04/05）+ 内核 C7d 只读暴露（`050e286`） | [DESIGN](./mind_spark/DESIGN.md) · [LINKAGE](./mind_spark/LINKAGE.md) · [CORE](./mind_spark/CORE_CHANGES.md) |
| 7 | **`night_digest`** | 睡后/定时全天一次统一反刍中枢：近 3–5 日客观阶段印象 + 其它 Mod 提示词插入总线 | C6a（CC-01/03/06/07） | [DESIGN](./night_digest/DESIGN.md) · [LINKAGE](./night_digest/LINKAGE.md) · [CORE](./night_digest/CORE_CHANGES.md) |

### 第三梯队：高频实用与兴趣延伸（复用 C6 底座 + `night_digest`，3 个）

| 序 | Mod | 核心定位 | 内核前置 | 专属文档 |
| :--- | :--- | :--- | :--- | :--- |
| 8 | **`routine_keeper`** | 托付即守约的准点单次提醒 + 预制详尽词表防智障的周期习惯守护（独立不耦合 `mind_spark`） | C6a（CC-03/06/07/11）+ C6b（CC-04） | [DESIGN](./routine_keeper/DESIGN.md) · [LINKAGE](./routine_keeper/LINKAGE.md) · [CORE](./routine_keeper/CORE_CHANGES.md) |
| 9 | **`shared_shelf`** · ✅ 代码已交付 | 夜间预制精炼词条与常用别名、白天经 CC-11 规则匹配直接拼接的共同书影音游架。**M9 代码已交付（提交号待合入后回填），生产自动挂卡已由宿主 `927db78` 的通用钩子 `_bind_digest_cards` 接通（本轮终端实测 `/shelf card` 与 `/night_digest status` 均显示已挂载）；真实节奏与真实模型效果联调未跑** | 依赖 `night_digest` + C6a（CC-03/11；自动建表运行期仍需 `night_digest` 与本 Mod 同时启用，挂卡由宿主自动完成） | [DESIGN](./shared_shelf/DESIGN.md) · [LINKAGE](./shared_shelf/LINKAGE.md) |
| 10 | **`web_surfer`** | 可配关心方向 + 总结线索极低频自发联网冲浪，严选去重递交 `mind_spark` 或进短期顺嘴池 | C6a（CC-03/06/07/11）+ C6c（CC-08） | [DESIGN](./web_surfer/DESIGN.md) · [LINKAGE](./web_surfer/LINKAGE.md) · [CORE](./web_surfer/CORE_CHANGES.md) |

### 第四梯队：v0.3 多模态与内容代读（1 个）

| 序 | Mod | 核心定位 | 内核前置 | 专属文档 |
| :--- | :--- | :--- | :--- | :--- |
| 11 | **`link_reader`** · ✅ 代码已交付 | 当轮 URL 正文代读（最多 4 条，宿主注入正文或客观占位）；保留首条检索摘录与 2–3 轮追问窗口 | C6a（CC-03/11）+ C6c（CC-08）+ 宿主 URL 代读挂起口 + `network: true`（开关见下） | [DESIGN](./link_reader/DESIGN.md) · [LINKAGE](./link_reader/LINKAGE.md) · [CORE](./link_reader/CORE_CHANGES.md) |

> **`life_calendar` M8-B 交付口径（2026-12-17）**：代码侧已闭环（任务卡 `digest_card` / 回传核验 `digest_bridge` / 自动账本 `auto_events` + 手动清单合并，含幂等、手动优先冲突裁决、提取失败静默降级）。**生产自动挂卡已接通（历史「需外部装配」口径已过时）**：宿主 `927db78` 已提供通用挂卡钩子 `ModHost._bind_digest_cards()`——`on_process_start` 之后自动把 `night_digest.register_digest_card` 注入本 Mod 公开的 `bind_digest_card`，`on_night_digest_done` 回传链路同时在位；本 Mod 仍按红线不 import 兄弟 mod，生产环境无需外部装配方手动挂卡。单测中的 Fake 注册回调与测试侧显式装配（`tests/test_mod_life_calendar_digest_contract.py`）属历史测试口径，仅验证公开契约兼容。**仍需注意**：启用依赖 `night_digest` 与本 Mod 同时开启（默认均关闭）；宿主自动挂卡路径未纳入 M12 离线组合测试，真实节奏联调（`DEV_ORDER.md` §五 第 5 项）与真实模型效果验证均未执行。详见 [DEV_ORDER.md](./DEV_ORDER.md) §四「M8-B 交付状态与遗留缺口」。

> **`shared_shelf` M9 交付口径（2026-12-17）**：代码侧已闭环（书架层增量覆盖与确定性淘汰、别名归一化与全局唯一、零虚构词条护栏、CC-11 精准路 / 盘点路规则注册与热更新、只注入命中少数条目的动态块、`on_night_digest_done` 回传核验、`/shelf` 管理员子命令，含默认关闭零变更与静默降级单测）。**生产自动挂卡已接通（历史「需外部装配」口径已过时）**：宿主 `927db78` 的通用挂卡钩子 `ModHost._bind_digest_cards()` 已在 `on_process_start` 后自动调用 `shared_shelf.bind_digest_card(night_digest.register_digest_card)`，`on_night_digest_done` 回传同时接通，本轮终端实测 `/shelf card` 与 `/night_digest status` 均显示已挂载；本 Mod 仍按红线不 import 兄弟 mod，生产环境无需外部装配方。单测中的 Fake 注册回调与测试侧显式装配属历史测试口径。立即触发夜间提取仍用 `/night_digest run`；启用依赖 `night_digest` 与本 Mod 同时开启（默认均关闭）。宿主自动挂卡路径未纳入 M12 离线组合测试，真实节奏联调（`DEV_ORDER.md` §五 第 5 / 7 项）与真实模型效果验证均未执行。详见 [DEV_ORDER.md](./DEV_ORDER.md) §四「M9 交付状态与遗留缺口」。

> **`mind_spark` C7d 提醒交付口径（2026-12-17）**：权威规格见 `PLAN.md` §11.16.6（提醒载体是 Mod）。内核只读暴露已合入（提交 `050e286`，稳定键 `c7.upcoming_facts`），**本批只做 Mod 侧**：`mods/mind_spark/reminders.py`（只读筛选 + 本地送达账本 `modsdata/mind_spark/reminders.json`）、`params.py`（`fact_scan_seconds` 默认 300 / `fact_window_hours` 默认 24 / `fact_followup_enabled` 默认 **false** / `fact_followup_cooldown_hours` 默认 24）、`deliberation.py` + `engine.py`（`SCENE_REMINDER` 候选）、`runtime.py`（节流扫描、手动扫描、重置、仅成功回执后记账）。
>
> **生效前提**：`c7_enabled=true` + 本 Mod `enabled: true`（默认关闭） + 宿主只读视图可用；任一不满足即零候选、零模型调用、零写入。**候选仍必须过四道滤网与未回复熔断**（睡眠静音、睡前过渡、醒来补课、离线时段、情绪收着 / 偏闷、对话冷却、主动间隔一律优先，手动扫描也不穿透），开口仍走 `request_proactive` 统一主动回合。**不写内核表**：对 `reminded` 只读，去重完全由本地账本承担（同一 `fact_id` 默认只提醒一次、跨重启不重复）。事后跟进为可选能力、默认关闭，开启后仍走同一套滤网 + 独立长冷却且每条最多一次；视图为空时不从历史快照跟进。
>
> **遗留缺口**：`mods/mind_spark/commands.py` 尚未接入 `/spark reminders` / `/spark scan_reminders` / `/spark reset_reminders`（不带参数；清空账本但保留熔断与主动冷却），QQ 侧暂无法直接联调提醒清单；真实节奏与真实模型效果未跑（`@pytest.mark.integration`）；未纳入 M12 离线联调。详见 [DEV_ORDER.md](./DEV_ORDER.md) §四「M7 `mind_spark` C7d 交付状态与遗留缺口」与 [DESIGN.md](./mind_spark/DESIGN.md) §七。

> **M10 `link_reader` 正文代读启用条件**：`config/mods/link_reader.yaml` 设置 `enabled: true`（默认关闭）和 `network: true`；同时开启 `mod_host.enabled`、`mod_host.url_body_enabled`（默认关闭）、`mod_host.gate_enabled`、`mod_host.inject_enabled`，并保证 Mod 后台通道可用（`async_worker.enabled` 或 `async_worker.mod_jobs_enabled` 至少开启一个）。**当前服务器 `gate_enabled=false`，须改为 `true` 并核对其余条件。**
>
> **当轮正文**：`delegate_url_read_request(turn)` 只从 `turn.text` 保序去重选取最多 4 条合规 HTTP(S) URL，不预取、不等待。宿主以 `url_body` 模式提交并负责挂起、合批及注入；限流、队列拒绝、超时或正文为空时，宿主按链接编号给客观占位。Mod 不自行抓取或注入正文，代读当轮不展示检索摘录。
>
> **检索降级**：正文关闭、无代读挂钩、代读被拒或正文为空时，仍保留 `bind_net_explorer` 的 `search` 路径。仅检索首条 URL，query 超过 200 字符拒绝而不截断；检索获准且结果就绪后，后续 CC-11 窗口命中才注入 `title` / `summary` / `url` 纯文本不可信摘录，不冒充正文。外部材料不进静态头或后续 History 正文。脱敏摘录缓存落 `modsdata/link_reader/cache`，默认 `snapshot_exclude`；管理员可用 `/link status | read <url> | clear`。
>
> **追问窗口与按域名选缓存**：每条链接从提交后的下一轮独立计时；`modsdata/link_reader/params.yaml` 的 `carry_turns` 仅允许整数 2 或 3，缺省或非法时取 2。当前窗口内直接点名其他域名时，不展示当前记录；只有明确询问摘录且该域名的缓存仍在自身窗口内，才展示对应摘录。域名命中不续期，**过期后即使点名域名并明确询问摘要，也不注入缓存**。
>
> **明确后置**：无字幕视频理解、超长文档秒级速读、实时速读模型选择。正文代读不承诺独立提取视频字幕；向 `night_digest` / `shared_shelf` 暴露链接元数据本批亦未做。
>
> **离线单测覆盖（5 个文件，零真实网络 / LLM / embedding）**：`tests/mods/test_link_reader_delegate.py`（授权与默认关闭、宿主注入正文、空正文或拒绝时的编号占位、纯检索从占位到追问摘录、代读异常后仍可检索）；`tests/test_mod_link_reader.py`（公开挂钩仅取当轮 URL、非法过滤与四条上限、不阻塞、钩子异常隔离、首条检索及 CC-11 追问窗口不受代读干扰、缓存脱敏与 `/link`）；`tests/mods/test_link_reader_core.py`（`urls` / `blocks` / `params` 纯函数与源码纪律）；`tests/mods/test_link_reader_rules.py`（规则 ID / 词表上限 / `carry_turns` 两档及非法值回退 / 域名热更新不重置 URL 顺延 / 窗口重叠时明确询问只展示指定域名摘录 / 过期后点名询问摘要及后续顺延均不注入）；`tests/mods/test_link_reader_runtime.py`（提交、非阻塞轮询、归一化、缓存 TTL / 条数 / 落位 / 脱敏、新链接不延长旧窗口、重启恢复缓存但不恢复窗口、钩子异常隔离）。
> **未覆盖**：真实网络 / 真实模型效果未跑（`@pytest.mark.integration`）；未纳入 M12 离线联调，真实 QQ 网关下 `/link` 未验证；两条链接窗口重叠时，仅点名其他域名、未明确询问摘录应不注入的分支，尚无单独断言。详见 [DEV_ORDER.md](./DEV_ORDER.md) §四「M10 交付状态与遗留缺口」。

---

## 二、2026-12-14 重构精简与演进记录（留痕）

| 处置 | 原规划项 | 去向与理由 |
| :--- | :--- | :--- |
| 🔀 拆改重构 | `human_state` → **`sleep_rhythm`**；`mood_state` → **`mood_climate`**；`heartbeat_mind` → **`mind_spark`**；`sleep_consolidation` → **`night_digest`** | 彻底去除肉身/生理模拟与越权写主库，统一升级为活人感行为闭环与全生态夜间提取总线 |
| ✂️ 拆分精炼 | `ambient_context` → **`weather_sense`** + **`life_calendar`**；`media_bridge` → **`link_reader`** | 剥离不相关职责；原跑步/PC 本地活动暗线暂搁，QQ 表情包依个人习惯彻底移除 |
| ⬆️ 升级池位 | **`emoji_tone`** | 确定走动态区轻量提示词 + `mood_climate` 联动，零内核改造、无需等 v0.3 |
| ➡️ 转归内核 | `memory_extractor` | 移出 Mod 清单，转登记为内核原生改进项 **CC-09**（提纯源头剔除玩笑愿望 + 内核安全过期归档） |
| ❌ 正式砍掉 | `subtext_radar` / `inside_joke_lexicon` / `soul_evolution` / `model_backends` / `visual_snapshot` / `voice_note` / `recent-sessions` | 分别因：收益微弱易误判、已被内核 `glossary` 覆盖、自动改人设易漂移、并入内核原生能力、违背零虚构生活底线、暂不需要 TTS 语音、与内核 `<recent_sessions>` 重复 |

---

## 三、施工前硬约束速查（细则见 `AGENTS.md` / `MOD_SPEC.md`）

1. **默认关闭 & 可回滚**：`config/mods/<name>.yaml` 默认 `enabled: false`，关闭态主链路输出与 `system_instruction` 逐字节一致。
2. **严禁越界改内核**：Mod 施工批次 `app/` 零 diff；一切内核改造先按 [CORE_CHANGES.md](./CORE_CHANGES.md) 走独立内核批次。
3. **沙箱与测试隔离**：走 worktree 沙箱 + `tmp_path` + Fake 注入，零真实网络/LLM/embedding，`<verify_cmd>` 连续 2 轮全绿。
4. **行为与数据铁律**：严守零虚构编造、原则性与真实边界、双边视角同步、`fast_worker` 统一调用规范；数据只落 `modsdata/<name>/`，禁存密钥、单文件 ≤ 20 MB、仅用白名单扩展名。

---

## 四、M12 离线联调结论（2026-12-17）

> **范围**：`DEV_ORDER.md` §五 第 1～6 项的**离线**回归（`tmp_path` + Fake/Mock，注入假时钟；零真实网络 / LLM / embedding，零读写真实 `memory/` · `data/` · `modsdata/`）。覆盖对象为当时已交付的 9 个 Mod：`emoji_tone` / `mood_climate` / `night_digest` / `weather_sense` / `life_calendar` / `sleep_rhythm` / `routine_keeper` / `mind_spark` / `shared_shelf`（联调当时 `link_reader` / `web_surfer` 未开工，不在本轮范围；**`link_reader` MVP 已于 2026-12-17 另行交付，但未纳入本轮 M12 联调**，`web_surfer` 仍未开工）。**该轮联调只新增测试与文档，未改动任何 Mod 生产代码；其暴露的口径缺口（粘人度刻度不一致、未回复 → 粘人度回撤无事件驱动）已由 `22b706fd` 修复，见文末「缺口修复」小节。**

**已由 `tests/mods/test_m12_*.py` 覆盖并通过的条目**

| 项 | 覆盖内容 | 测试文件 |
| :--- | :--- | :--- |
| 全关闭基线 | 9 个 Mod 全关时宿主不加载任何 mod、每个注入端口为空、关闭态提示词与静态 `system_instruction` 逐字节一致、无额外文件写入 / 线程 / 套接字 | `test_m12_disabled_baseline.py` |
| 单 Mod 独立运行 | 逐个单独启用：无视图 / 无 peer / 无后台通道时安全降级；钩子抛异常被隔离、主链路不受影响；管理员 `/指令` 注册与只读子命令；声明模板合法（无凭据样式）；运行期只写 `modsdata/<name>/` 且扩展名与大小合规 | `test_m12_single_mods.py` |
| 基础状态组合 | `mood_climate` + `life_calendar` + `sleep_rhythm` 同时启用：只经宿主 `exposed_state` 只读消费、动态块互不污染、绝不进入静态 `system_instruction`、上游缺失或 `exposed_state` 抛错时降级 | `test_m12_state_combo.py` |
| 主动通道组合 | `routine_keeper`（CC-04）与 `sleep_rhythm`（CC-02）分别验证，均未与 `mind_spark` 同时首测；未到点不开口、冷却不复读、回执失败/挂起静默降级 | `test_m12_proactive_channels.py` |
| 夜间总线组合 | `sleep_rhythm` → `night_digest` → `life_calendar` B / `shared_shelf`：任务卡挂载与结果回传、无后台通道或任务客户端缺失时静默降级、入睡前不抢跑 | `test_m12_night_bus.py` |
| 主动总闸门组合 | `weather_sense` / `life_calendar` 的 `spark_signal` → `mind_spark`：睡眠静音拦截、未回复熔断拦截一切外部引信、同类信号长冷却后恢复、无锚点与普通天气保持沉默 | `test_m12_spark_gate.py` |
| 冲突裁决（`DEV_ORDER.md` §五 全部六条） | ① 作息硬上限 > 情绪粘滞；② 未回复熔断 > 一切外部引信（按 `mind_spark` 统一 `spark_signal` 通道断言）；③ 醒来补课 > 醒来主动开口；④ 双边已道别 > 入睡主动晚安（并含「未道别时晚安照常」对照）；⑤ 单向负反馈收敛（未回复只结算一次且熔断锁死）+ 粘人度连续负向单调回落后总闸门停止开口；⑥ 单次强托付提醒可穿透睡眠静音但**只送达该条、不借机闲聊**，周期习惯一律顺延 | `test_m12_conflicts.py` |

**明确未覆盖（不得当作已验证）**

1. **联网组合**（§五 第 7 项）：联调当时 `web_surfer` / `link_reader` 均未开工，相关组合未跑；`link_reader` MVP 已于 2026-12-17 另行交付但**未纳入本轮联调**，`web_surfer` 仍未开工。
2. **真机慢节奏观测**（§五 第 8 项）：全部结论均基于注入时钟与 Fake 后台，真实节奏下的表现留给服务器逐个验证。
3. **宿主 `async_worker.enabled=false` 下的后台执行路径**：测试台固定 `async_worker.enabled = false` + `mod_jobs_enabled = true`，并用零线程同步假队列顶替串行队列；本轮只覆盖「无后台通道 / 任务客户端缺失」的降级形态，**真实 `AsyncWorker` 线程调度、超时与优先级隔离未覆盖**。
4. **真实 QQ 网关下的 `/指令` 端到端联调**：本轮只验证宿主统一管理员命令口（CC-03）本身，未在真实 QQ 网关侧端到端跑过。
5. **生产自动挂卡 —— 已接通，真实节奏联调未跑**：`life_calendar` B 与 `shared_shelf` 的夜间任务卡已由宿主 `927db78` 的通用钩子 `ModHost._bind_digest_cards()` 自动挂载（`on_process_start` 后自动调用各 Mod 的 `bind_digest_card(night_digest.register_digest_card)`），`on_night_digest_done` 回传同时接通，本轮终端实测 `/shelf card` 与 `/night_digest status` 均显示已挂载；测试侧显式装配与 Fake 注册回调属历史测试口径。**仍未覆盖**：宿主自动挂卡路径未纳入本轮 M12 离线组合测试，真实节奏（§五 第 5 项）与真实模型效果联调未跑，且依赖 `night_digest` 与对应 Mod 同时启用（默认均关闭）。
6. **真实模型效果联调**：属 `@pytest.mark.integration`，本轮未执行；`life_calendar` M8-B 与 `shared_shelf` M9 的「真实节奏与真实模型效果联调未跑」缺口表述**继续有效**。
7. **已知缺口保留（待 L1 拍板）**：`emoji_tone` 的 CC-03 管理员 `/emoji` 指令本轮仍未实现、未交付（`DEV_ORDER.md` M0 行已记录），联调仅断言它「未注册任何命令」，未改生产代码补命令。

**本轮暴露的口径冲突（第 2 / 3 条已由 `22b706fd` 修复；第 1 条仍未处理，不得当作已验证）**

1. **裁决 2 的口径冲突**：`routine_keeper` 的提醒**不经过** `mind_spark` 的 `spark_signal` 通道（其 `engine._blocked` 只读 `sleep_rhythm` / `life_calendar`，从不读 `mind_spark`），而 `MOD_LINKAGE.md` §四.6 明确「单次提醒契约 > 未回复熔断 / 睡眠静音」。因此联调**未**断言「熔断期间 `routine_keeper` 提醒不开口」，该冲突留待 L1 拍板。
2. **裁决 5 的实现缺口 —— 已修复（`22b706fd`）**：`mood_climate.on_event` 现同时消费 `mind_spark` 广播的 `on_proactive_outcome`：`engaged` → 粘人度正向微调、`unanswered` → 负向回撤（只动粘人度、心情轴不动、不推进 cursor），原因取 `payload.reason`（截断 60 字，缺失 / 非 printable 用固定客观文案），经 `runtime.commit` 落盘，落盘失败只记 1 条 WARNING；事件异常自捕获不抛宿主；非法 payload（`非 dict / 缺 outcome / 缺 at / 取值非法`）静默忽略、零状态变更；`on_woke_up` 行为不变。定向覆盖见 `tests/test_mod_mood_climate.py`。
3. **跨 Mod 粘人度刻度不一致 —— 已修复（`22b706fd`）**：`sleep_rhythm._clinginess()` 现以 `mood_climate.exposed_state()` 同时暴露的 `clinginess_base` 为锚，把 0–100 归一化为 0–1（`0.5 + (value - base) / (2 * base)`，clamp 到 [0, 1]：基线 → 0.5、贴近 → > 0.5、收着 → < 0.5；基线缺失 / 非法时退化为 `value / 100`；无基线且值已在 [0, 1] 的旧口径仍原样接受；`None` / 非法值仍回 `None`）。冷却调制真实生效，「最晚硬上限恒优先」语义不变。定向覆盖见 `tests/test_mod_sleep_rhythm.py`。
4. **M12 联调用例的历史口径注释尚未同步**：`tests/mods/test_m12_conflicts.py` / `tests/mods/test_m12_state_combo.py` 的 docstring 与部分断言仍写「刻度不一致 / 无事件驱动实现、只验证两半」，属联调当时的记录；生产代码已按第 2 / 3 条修复，真实链路回归以 `tests/test_mod_mood_climate.py` 与 `tests/test_mod_sleep_rhythm.py` 的定向用例为准，不得据此认为跨 Mod 真实链路已在 M12 组合测试中验证。
