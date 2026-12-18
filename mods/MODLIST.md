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
| 3 | **`life_calendar`** · ✅ 已交付（A + B） | 法定节假日与调休补班 + 个人重大事件与纪念日（三段式时间感，手动清单独立可用）。**M3-A 已交付，验收提交号 Stage 1 `54c56c9b` / Stage 2 `37967b0b`（历史记录保留）；M8-B 夜间自动提取与行程改期/取消回传代码已交付（`527989d7` / `aad4ffea`），但生产自动挂卡仍需外部装配，不得视为已联通** | C6a 公共口（CC-03 / CC-11 规则匹配；自动提取运行期仍需 `night_digest` 启用并完成挂卡装配） | [DESIGN](./life_calendar/DESIGN.md) · [LINKAGE](./life_calendar/LINKAGE.md) |

### 第二梯队：活人感核心底座与夜间大脑（需 v0.3 末期 C6a / C6b，4 个）

| 序 | Mod | 核心定位 | 内核前置 | 专属文档 |
| :--- | :--- | :--- | :--- | :--- |
| 4 | **`sleep_rhythm`** · ✅ 已交付 | 围绕睡眠周期的在场节律、睡前收敛、底线果断下线、醒来到点通读补课。**M4 已交付，验收提交号 `5ebad370`** | C6a（CC-01/03/11）+ C6b（CC-02） | [DESIGN](./sleep_rhythm/DESIGN.md) · [LINKAGE](./sleep_rhythm/LINKAGE.md) · [CORE](./sleep_rhythm/CORE_CHANGES.md) |
| 5 | **`mood_climate`** | 双轴情绪气候（心情 + 社交自尊心粘人度），坦诚克制、隔夜留有余温 | C6a（CC-01/03/06/07） | [DESIGN](./mood_climate/DESIGN.md) · [LINKAGE](./mood_climate/LINKAGE.md) · [CORE](./mood_climate/CORE_CHANGES.md) |
| 6 | **`mind_spark`** | 短期挂念回响 + 统一外部引信枢纽 + 四道活人滤网 + 不回无下一条 + 专属早晚安 | C6a（CC-01/03/06/07/11）+ C6b（CC-04/05） | [DESIGN](./mind_spark/DESIGN.md) · [LINKAGE](./mind_spark/LINKAGE.md) · [CORE](./mind_spark/CORE_CHANGES.md) |
| 7 | **`night_digest`** | 睡后/定时全天一次统一反刍中枢：近 3–5 日客观阶段印象 + 其它 Mod 提示词插入总线 | C6a（CC-01/03/06/07） | [DESIGN](./night_digest/DESIGN.md) · [LINKAGE](./night_digest/LINKAGE.md) · [CORE](./night_digest/CORE_CHANGES.md) |

### 第三梯队：高频实用与兴趣延伸（复用 C6 底座 + `night_digest`，3 个）

| 序 | Mod | 核心定位 | 内核前置 | 专属文档 |
| :--- | :--- | :--- | :--- | :--- |
| 8 | **`routine_keeper`** | 托付即守约的准点单次提醒 + 预制详尽词表防智障的周期习惯守护（独立不耦合 `mind_spark`） | C6a（CC-03/06/07/11）+ C6b（CC-04） | [DESIGN](./routine_keeper/DESIGN.md) · [LINKAGE](./routine_keeper/LINKAGE.md) · [CORE](./routine_keeper/CORE_CHANGES.md) |
| 9 | **`shared_shelf`** · ✅ 代码已交付 | 夜间预制精炼词条与常用别名、白天经 CC-11 规则匹配直接拼接的共同书影音游架。**M9 代码已交付（提交号待合入后回填），但生产自动挂卡仍需外部装配，不得视为已联通；真实节奏与真实模型效果联调未跑** | 依赖 `night_digest` + C6a（CC-03/11；自动建表运行期仍需 `night_digest` 启用并完成挂卡装配） | [DESIGN](./shared_shelf/DESIGN.md) · [LINKAGE](./shared_shelf/LINKAGE.md) |
| 10 | **`web_surfer`** | 可配关心方向 + 总结线索极低频自发联网冲浪，严选去重递交 `mind_spark` 或进短期顺嘴池 | C6a（CC-03/06/07/11）+ C6c（CC-08） | [DESIGN](./web_surfer/DESIGN.md) · [LINKAGE](./web_surfer/LINKAGE.md) · [CORE](./web_surfer/CORE_CHANGES.md) |

### 第四梯队：v0.3 多模态与内容代读（1 个）

| 序 | Mod | 核心定位 | 内核前置 | 专属文档 |
| :--- | :--- | :--- | :--- | :--- |
| 11 | **`link_reader`** | 专注 URL、视频与长文档代读（读不到坦诚不装懂，不污染个人记忆；部分能力待 v0.3 细化） | v0.3 C3 + C4'（CC-10）+ C6a（CC-03/11）+ 网络出口审批 | [DESIGN](./link_reader/DESIGN.md) · [LINKAGE](./link_reader/LINKAGE.md) · [CORE](./link_reader/CORE_CHANGES.md) |

> **`life_calendar` M8-B 交付口径（2026-12-17）**：代码侧已闭环（任务卡 `digest_card` / 回传核验 `digest_bridge` / 自动账本 `auto_events` + 手动清单合并，含幂等、手动优先冲突裁决、提取失败静默降级）。**生产环境仍不会自动挂卡**：宿主未提供 `bind_digest_card` 钩子，而本 Mod 按红线不 import 兄弟 mod，需外部装配方显式调用 `life_calendar.bind_digest_card(night_digest.register_digest_card)`；单测中的 Fake 注册回调与测试侧显式装配（`tests/test_mod_life_calendar_digest_contract.py`）仅验证公开契约兼容，不代表宿主已自动挂载。真实节奏联调（`DEV_ORDER.md` §五 第 5 项）与真实模型效果验证均未执行。详见 [DEV_ORDER.md](./DEV_ORDER.md) §四「M8-B 交付状态与遗留缺口」。

> **`shared_shelf` M9 交付口径（2026-12-17）**：代码侧已闭环（书架层增量覆盖与确定性淘汰、别名归一化与全局唯一、零虚构词条护栏、CC-11 精准路 / 盘点路规则注册与热更新、只注入命中少数条目的动态块、`on_night_digest_done` 回传核验、`/shelf` 管理员子命令，含默认关闭零变更与静默降级单测）。**生产环境仍不会自动挂卡**：宿主未提供通用挂卡钩子，而本 Mod 按红线不 import 兄弟 mod，需外部装配方显式调用 `shared_shelf.bind_digest_card(night_digest.register_digest_card)`；单测中的 Fake 注册回调与测试侧显式装配仅验证公开契约兼容。立即触发夜间提取请用 `/night_digest run`。真实节奏联调（`DEV_ORDER.md` §五 第 5 / 7 项）与真实模型效果验证均未执行。详见 [DEV_ORDER.md](./DEV_ORDER.md) §四「M9 交付状态与遗留缺口」。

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
