# Mod 全局联动总表（mods/MOD_LINKAGE.md）

> **定位**：全局跨 Mod 联动总览索引（用于一眼盘点全局信号流向、检查依赖与防环路）。  
> **分文件维护约定**：每个 Mod 目录下固定拆分为独立文档——`DESIGN.md`（自身独立功能与行为表现）、`LINKAGE.md`（该 Mod 专属的对外产出、外部消费与联动细节），以及按需建立的 `CORE_CHANGES.md`（内核改造要求）；本文件汇总各 Mod 的 `LINKAGE.md` 便于全局盘点。

---

## 一、联动总则

1. **低耦合协作**：Mod 之间绝不直接互相调用内部逻辑，统一通过**只读状态暴露**与**轻量事件广播**协作。
2. **独立可降级**：任意关闭或卸载某一个 Mod，其余 Mod 必须自动退回自身默认配置平稳运行；同时启用时自动咬合、放大活人感。
3. **单一真相源**：每条联动关系明确发布方、消费方、状态/事件含义、预期行为表现及状态（✅ 已定稿 / 📝 讨论中 / ⏳ 预留槽位）。

---

## 二、各 Mod 信号清单（产出总览）

| Mod | 状态 | 独立联动文档 | 暴露的只读状态 | 广播 / 接收的轻量事件 |
| :--- | :--- | :--- | :--- | :--- |
| **`sleep_rhythm`** | ✅ 已定稿 | [sleep_rhythm/LINKAGE.md](./sleep_rhythm/LINKAGE.md) | 当前四态（`AWAKE` / `WINDING_DOWN` / `SLEEPING` / `WAKING_UP`）、进入当前态时间、本周期计划入睡/起床时间、昨晚晚睡偏移、是否存在离线积压 | 广播：`on_entering_winding_down`、`on_entering_sleep`、`on_woke_up(has_pending)` |
| **`mood_climate`** | ✅ 已定稿 | [mood_climate/LINKAGE.md](./mood_climate/LINKAGE.md) | 心情状态值与姿态档位、粘人度状态值与姿态档位、当前有效客观原因（`reason`）、默认基线参考、更新时间 | 无广播（被动状态引擎，不主动发行为指令） |
| **`mind_spark`** | ✅ 已定稿 | [mind_spark/LINKAGE.md](./mind_spark/LINKAGE.md) | 是否处于未回复熔断态（`awaiting_reply`）、最近一次主动开口时间、最近一次主动开口是否已获回应 | 广播：`on_proactive_outcome`；统一接收：`spark_signal`（外部引信纸条） |
| **`weather_sense`** | ✅ 已定稿 | [weather_sense/LINKAGE.md](./weather_sense/LINKAGE.md) | 当前气象异动状态与类型、今明客观气象极简摘要、最近刷新时间 | 广播：向 `mind_spark` 递交异常天气 `spark_signal`（外部引信） |
| **`life_calendar`** | ✅ 已定稿 | [life_calendar/LINKAGE.md](./life_calendar/LINKAGE.md) | 今日日期属性（工作日/周末/节假日/调休补班）、近期大节与假期节点、临近个人重大事件 | 广播：重大日子向 `mind_spark` 递交 `spark_signal`；向 `night_digest` 挂载重大事件提取槽位 |
| **`night_digest`** | ✅ 已定稿 | [night_digest/LINKAGE.md](./night_digest/LINKAGE.md) | 最近夜间反刍时间、最新“近几日客观阶段印象”、覆盖游标区间 | 监听 `sleep_rhythm` 入睡触发全天一次分析；接收各 Mod 提示词插入挂载并分发回传；广播 `on_night_digest_done` |
| **`routine_keeper`** | ✅ 已定稿 | [routine_keeper/LINKAGE.md](./routine_keeper/LINKAGE.md) | 当前活跃单次提醒数与最近待触发时间、当前启用周期习惯列表 | 无广播（发声独立复用宿主 CC-04，不经过 `mind_spark`） |
| **`shared_shelf`** | ✅ 已定稿 | [shared_shelf/LINKAGE.md](./shared_shelf/LINKAGE.md) | 按类别整理的书架作品摘要与用户喜好倾向 | 向 `night_digest` 挂载书影音词条提取槽位（不主动向 `mind_spark` 推骚扰消息） |
| **`web_surfer`** | **`[规划中 / 暂搁置，未实装]`** | [web_surfer/LINKAGE.md](./web_surfer/LINKAGE.md) | 最近探索/分享时间、短期顺嘴池有效条目数 | 广播：严选新鲜精品向 `mind_spark` 递交 `spark_signal`；消费 `shared_shelf` / `night_digest` 作为兴趣线索 |
| **`emoji_tone`** | 🗑️ 已移出 v0.3.1 发行版 | — | 无（源码与模板已移出发行版） | 原设计消费 `mood_climate` / `sleep_rhythm` 动态调节 Emoji 频率（已移出） |
| **`link_reader`** | ✅ 核心定稿（部分待 v0.3） | [link_reader/LINKAGE.md](./link_reader/LINKAGE.md) | 近期代读链接/视频的极简客观标题与主题元数据（标明外部来源） | 无主动广播（供 `night_digest` 与 `web_surfer` 只读引用） |

> 后续每完成一个 Mod 的 `DESIGN.md` 与 `LINKAGE.md` 定稿，即同步补全本表与下方联动矩阵。

---

## 三、全局联动矩阵（行为表现层）

### 3.1 情绪气候驱动其它 Mod（`mood_climate` → 其它）

| 状态 | 发布方 | 信号 | 消费方 | 预期行为表现 |
| :--- | :--- | :--- | :--- | :--- |
| ✅ 已定稿 | `mood_climate` | 状态：粘人度（`clinginess`） | `sleep_rhythm` | 调节 `WINDING_DOWN` 睡前过渡期的冷却容忍时长：粘人度高时更舍不得立刻下线，低时聊完很快收工离线（**不突破最晚硬上限**） |
| ✅ 已定稿 | `mood_climate` | 状态：粘人度（`clinginess`）+ 心情姿态 + `reason` | `mind_spark` | 调制长静默发酵频率、开口严格度与语气分寸；低粘人或心情偏闷时大幅克制沉默，体现社交自尊心 |
| 🗑️ 已移出 | `mood_climate` | 状态：心情姿态与粘人度姿态 | `emoji_tone`（已移出 v0.3.1） | 偏暖/高粘人时略微灵动；偏闷/低粘人（收着点）时自动降档或退回纯文字（禁用 emoji） |

### 3.2 睡眠节律驱动其它 Mod（`sleep_rhythm` → 其它）

| 状态 | 发布方 | 信号 | 消费方 | 预期行为表现 |
| :--- | :--- | :--- | :--- | :--- |
| ✅ 已定稿 | `sleep_rhythm` | 事件：`on_woke_up` | `mood_climate` | 触发**隔夜沉淀**：昨晚轻微情绪毛刺基本归位；较深的冷落或不愉快大幅缓和但保留少许余温，待次日好好互动后再彻底散开 |
| ✅ 已定稿 | `sleep_rhythm` | 状态：当前四态 | `mind_spark` | 接管思考与发言窗口：`SLEEPING` 彻底停机静音，`WINDING_DOWN` 禁止开启新话题 |
| ✅ 已定稿 | `sleep_rhythm` | 事件：`on_entering_winding_down` | `mind_spark` | 立即停止主动起新话题的后台评估 |
| ✅ 已定稿 | `sleep_rhythm` | 事件：`on_entering_sleep` | `mind_spark` | 触发一次入睡收尾防打卡评估：当天未聊过或刚才双边对话末尾已道别则静默跳过，否则评估是否轻道一句收尾 |
| ✅ 已定稿 | `sleep_rhythm` | 事件：`on_woke_up(has_pending)` | `mind_spark` | 有积压消息时静默退让，交由 `sleep_rhythm` 补课回复一并带过；无积压且未熔断时触发一次即时醒来思考（不打卡早安） |

### 3.3 主动表达反馈情绪气候（`mind_spark` → 其它）

| 状态 | 发布方 | 信号 | 消费方 | 预期行为表现 |
| :--- | :--- | :--- | :--- | :--- |
| ✅ 已定稿 | `mind_spark` | 事件：`on_proactive_outcome` | `mood_climate` | 主动搭话被用户积极接住 → 正向微调；长时间未回触发未回复熔断 → 粘人度小幅回撤并记录真实客观原因 |

### 3.4 统一外部引信口（上游素材 Mod → `mind_spark`）

| 状态 | 发布方 | 信号 | 消费方 | 预期联动方向 |
| :--- | :--- | :--- | :--- | :--- |
| ✅ 已定稿 | `weather_sense` | 事件：`spark_signal`（明显异常天气 / 久阴骤晴，带独立长冷却） | `mind_spark` | 统一作为真实外部锚点进入四道活人滤网评估，绝不播报普通日常天气 |
| ✅ 已定稿 | `life_calendar` | 事件：`spark_signal`（生日 / 重要纪念日 / 大节 / 个人大事） | `mind_spark` | 统一作为真实外部锚点进入四道活人滤网评估，绝不 00:00 打卡 |
| ⏸️ 暂搁置 | `web_surfer`（`[规划中 / 暂搁置，未实装]`） | 事件：`spark_signal`（严选合口味新内容 / 独立音乐，带 2–4 天长冷却与去重） | `mind_spark` | 统一作为真实外部锚点进入四道活人滤网评估，未发出可暂存短期顺嘴池 |
| ⏳ 预留 | 未来其它素材 Mod | 事件：`spark_signal`（客观发现/动态） | `mind_spark` | 统一递纸条投递，无需修改 `mind_spark` 本体 |

### 3.5 其它已定稿与预留联动槽位

| 状态 | 发布方 | 信号 | 消费方 | 预期联动方向 |
| :--- | :--- | :--- | :--- | :--- |
| ✅ 已定稿 | `life_calendar` | 状态：法定节假日与调休补班标记 | `sleep_rhythm` | 法定节假日自动切入周末作息基准，周末调休补班自动切回工作日作息基准 |
| ✅ 已定稿 | `life_calendar` | 状态：法定节假日与调休补班标记 | `routine_keeper` | “工作日”周期习惯在法定节假日自动放假不打扰，在周末调休补班时照常提醒 |
| ✅ 已定稿 | `sleep_rhythm` | 状态：当前作息四态 | `routine_keeper` | 单次强托付提醒落在睡眠期允许守约穿透静音送达（发完继续离线不闲聊）；普通周期习惯尊重睡眠边界 |
| 🗑️ 已移出 | `sleep_rhythm` | 状态：当前作息四态 | `emoji_tone`（已移出 v0.3.1） | 处于 `WINDING_DOWN` 睡前过渡期时自动放轻，不发亢奋表情 |
| ✅ 已定稿 | `sleep_rhythm` | 事件：`on_entering_sleep` | `night_digest` | 彻底入睡后触发全天双边对话统一一次分析，向 `life_calendar` 等挂载 Mod 分发提取结果 |
| ✅ 已定稿 | `night_digest` | 提示词插入槽位与结果回传 | `life_calendar`、`shared_shelf`（及后续低频 Mod） | 各低频 Mod 插入提取提示词片段，由 `night_digest` 统一调用 `fast_worker` 一次分析后定向回传数据 |
| ⏸️ 暂搁置 | `shared_shelf`、`night_digest`、`link_reader` | 状态：书架喜好摘要 + 近几日客观印象 + 近期代读标题/主题 | `web_surfer`（`[规划中 / 暂搁置，未实装]`） | 提供鲜活的近期兴趣线索，配合用户手动配置方向做极低频自发搜索 |
| ✅ 已定稿 | `link_reader` | 状态：当天代读链接/视频的极简标题与客观主题 | `night_digest` | 夜间反刍读到裸 URL 时补全对应作品/主题上下文，防止复盘断片并协助 `shared_shelf` 记准作品 |

---

## 四、优先级与冲突裁决（防打架、防死循环）

当多个 Mod 同时生效且方向可能冲突时，按以下最高裁决执行：

1. **作息硬边界 > 情绪粘滞**：即使 `mood_climate` 粘人度极高，拉长了睡前冷却容忍，`sleep_rhythm` 的最晚离线硬上限依然具有最高权威——到点必须果断离线，守住“原则性与说到做到”。
2. **未回复熔断 > 一切外部引信**：只要 `mind_spark` 上一条主动消息未获回复，任何外部引信（含天气、冲浪、醒来机会窗）一律拦截，绝不发第二条。
3. **醒来补课 > 醒来主动开口**：`sleep_rhythm` 醒来存在实质离线积压时，补课回合拥有独占权，`mind_spark` 必须无条件静默退让，严禁同时发出补课消息与主动早安造成撞车。
4. **双边已道别 > 入睡主动晚安**：若主对话末尾双方已经道过晚安，`mind_spark` 收到 `on_entering_sleep` 必须跳过，杜绝连发两条晚安。
5. **单向负反馈收敛**：主动发信未回 → `mind_spark` 熔断锁死 + `mood_climate` 粘人度回撤 → 更克制安静，严禁形成“被冷落反而更频繁发消息刷存在感”的正反馈死循环。
6. **单次提醒契约 > 未回复熔断 / 睡眠静音（限单条送达）**：用户亲口托付给 `routine_keeper` 的单次定时提醒到点必达，不受 `mind_spark` 熔断或情绪低落拦截；落在睡眠期内允许穿透静音送达该提醒，发完继续保持离线、不借机闲聊。
