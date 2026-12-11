# Mod 规划（mods/ROADMAP.md）

> **v0.2 修订版，2026-12-09（L1 定型，用户拍板）。当前 16 个 mod。**
> **2026-12-12 补充**：**施工顺序以 `mods/MODLIST.md` 为准** —— 本文件是职责 / 依赖 / 快照级别的权威规划，但**不排期**；`MODLIST.md` 按「是否依赖 v0.3」拆成 **池 A（v0.2 即可用 13 个，前置仅 B5.2）** 与 **池 B（需 v0.3+ 4 个：含待立项 `emoji-tone`）**，池内按依赖梯队分层、层内按体验变化降序。合计 **17** = 本文 16 + 待立项 1。两文件冲突时：职责 / 依赖 / 快照级别以本文为准；**排期与施工顺序以 `MODLIST.md` 为准**。
> 来源：`aurora_mod.md`（15 个）+ `PLAN.md` 未完成项中可 mod 化者，已合并去重；2026-12-09 按「本体归 v0.2、非本体全下沉 mod」口径重切。
> 约束：**宿主接口（`PLAN.md` §10.2 批次 B5）未落地前，任何 mod 不得开工**。
> 规约：`mods/AGENTS.md`（铁律）、`mods/MOD_SPEC.md`（标准 + 快照义务）。
> **编号冲突裁决**：Stage 编号与归属一律以 `PLAN.md` 为准；本文件与之冲突处已按 `PLAN.md` 修订。

---

## 1. 合并 / 下沉 / 新开 / 作废

| 动作 | 原项 | 结果 |
| :--- | :--- | :--- |
| 🔀 合并 | `mood-state` ↔ PLAN S7b 情绪残余（`<mood_momentum>``） | **`mood-state`**（`<mood_momentum>`` 走宿主动态区槽位） |
| 🔀 合并 | `web-surfer` ↔ PLAN S10 RSS / 独立音乐源 | **`web-surfer`**（RSS + 音乐 + 自主冲浪） |
| 🔀 合并 | `media-bridge` ↔ media 短描述（`descriptions.jsonl`）+ §6.3 media 库索引 | **`media-bridge`**（**2026-12-12 修订：内核直读模态的短描述已归内核**；本 mod 改为承担**视频 / 链接 / 长文档代读** + 表情包 + media 索引） |
| 🔀 合并 | `ambient-context` ↔ PLAN S10 本地状态暗线 | **`ambient-context`**（天气 + 节假日 + 跑步 / PC 活跃） |
| ➕ **新开（2026-12-12）** | **emoji 输出**（v0.3 内核只输出文字） | **待立项 mod（暂名 `emoji-tone`，名字立项时定）**：路线二选一 —— ① 出站前**后处理**加 emoji（须走统一清洗出口，保证落盘 / 返回 / 展示三者逐字节一致）；② 经**挂钩 2** 注入「可以用少量 emoji」的提示让模型自己输出。**内核不改 `SOUL.md`** |
| 🔀 **下沉（2026-12-09）** | **PLAN S9 睡眠状态机**（`AWAKE`/`SLEEPING` + `pending_inbox`） | **`human-state`**：睡眠判定算法 = **每日活跃时间结束 + 静默阈值**（零 Token、只输出客观键值）。**拦截动作（入睡后不触发主模型推理、消息压 `pending_inbox`）由宿主第 8 挂钩「推理闸门」执行** —— mod 不得改主链路决策（`mods/AGENTS.md` §1 五问第 1/4 条） |
| 🔀 **下沉（2026-12-09）** | **PLAN S7b 睡眠日结** + 日内 120 条高水位安全阀 | **`sleep-consolidation`**：依赖从「S9」改为 **`human-state` 的入睡事件**；夜间反刍 / 客观碎片压缩 / 阶段印象 / 高水位折叠。**写 `memories` / 推进 `active_cursor_id` 属 `mods/AGENTS.md` §2.4「写权限须 L1 单独立项授权」，mod 立项时单独批** |
| ✂️ 拆开 | `memory-extractor` ↔ PLAN S8 提纯 | 提纯本体 = **内核（v0.2 B3）**；mod 只做**过期记忆归档** |
| ➕ **新开（2026-12-09）** | R9 `OpenAIResponsesClient`（relay GPT）+ `fast_worker_b` 接线 | **`model-backends`**：多协议 / 多模型后端接入（relay Responses API、M4 接线、后端优先级）。⚠️ 依赖宿主「模型后端注册口」—— B5 若不增设该挂钩，此 mod 须按内核立项走本体 Stage（新增实现类不改 `ChatClient.chat()` 签名 D14，但需宿主预留注册点） |
| ❌ **作废（2026-12-09）** | `recent-sessions`（跨会话近况摘要） | **与内核 S7a 重复，删除**。`<recent_sessions>` 由 `PLAN.md` §2 Stage 7a（v0.2 B2）实现 |

## 2. 梯队与依赖（16 个）

### 第一梯队（零前置依赖，5 个）

| Mod | 职责 | 关键约束 | 快照级别 |
| :--- | :--- | :--- | :--- |
| `memory-extractor` | 过期记忆归档（区分客观事实与玩笑/愿望） | 写/删主库须 L1 授权；提纯本体不在此 | L0 |
| **`human-state`** | 昼夜作息、熬夜疲劳、基础生理周期 + **睡眠判定（每日活跃时间结束 + 静默阈值）** | **零 Token** 全局状态机；只输出客观键值；**拦截由宿主推理闸门执行，mod 不得自行拦截主链路** | L1（可从时间 + `raw_logs` 重算） |
| `subtext-radar` | 按回复字数与间隔感知疲惫 / 低能量 | **零 Token**；只输出客观键值 | L1（可重算） |
| `media-bridge` | **视频 / 链接 / 长文档代读**（抓取或抽帧 → 提炼客观要点 → 挂钩 2 `<attached_file>` 注入）+ 按情绪发表情包 + media 库索引 | 描述须标「机器生成、非原文」，**不得当用户事实入库**；依赖**挂钩 2** + **第 10 挂钩服务口** + 网络出口白名单（代读需联网）；**图片 / 语音的短描述已归内核**（v0.3） | L0（描述文本）/ L1（表情包库） |
| `ambient-context` | 天气突变 + 周末节假日 + **本地状态暗线**（跑步 / PC 深夜活跃） | 天气类可重拉 → 不进快照；**跑步 / PC 活跃是本地历史事实 → L0 必推** | 混合 |

### 第二梯队（一阶依赖，5 个）

| Mod | 职责 | 依赖 | 快照级别 |
| :--- | :--- | :--- | :--- |
| `heartbeat-mind` | 后台走神 / 分享欲起伏，绑定**真实锚点**主动搭话 | 调度宿主（B5 挂钩 6）+ 主动出站通道（挂钩 5） | L1 |
| `routine-keeper` | 单次定时提醒 + 周期习惯督促 | 调度宿主 | L0（提醒与习惯） |
| `mood-state` | 活力 / 黏人度等短期情绪连续性（`<mood_momentum>`） | 动态区注入槽位（挂钩 2） | L0 |
| `inside-joke-lexicon` | 专属外号、暗语、日常梗 | **v0.2 B3 `glossary` 通道**（Upsert + 豁免衰减） | L0 |
| `shared-shelf` | 书 / 影 / 游 / 音及各自评价 | 自有结构化存储（挂钩 4） | L0 |

### 第三梯队（二阶组合，5 个）

| Mod | 职责 | 依赖 | 快照级别 |
| :--- | :--- | :--- | :--- |
| `web-surfer` | 带记忆线索自主冲浪 + RSS / 独立音乐源分享 | 网络出口白名单 + 主动出站 | L1（抓取缓存可重拉） |
| **`sleep-consolidation`** | 夜间反刍、客观碎片压缩、阶段印象、**日内高水位折叠** | **`human-state` 的入睡事件**（不再依赖内核 S9）；写权限须 L1 单独立项授权 | L0 |
| `soul-evolution` | 关系边界与语言微习惯的**增量补丁层** | 只读核心人设；`soul_patches.json` + 变更快照可回滚；**注入位置与 Prompt Cache 冲突待裁决**（§5.1） | L0 |
| `voice-note` | 情绪浓烈时低概率发拟真语音条 | **需 TTS 新依赖（L1 批准）** + 出站语音；**内核不内置任何生成后端** —— 走宿主**第 10 挂钩服务口** + v0.3 C4' 出站媒体管道；**主动出站强制 No-Anchor** | 待定 |
| **`model-backends`** | 多协议 / 多模型后端接入（relay Responses API、`fast_worker_b` 接线、后端优先级） | 宿主「模型后端注册口」= **第 9 挂钩，注册表已由 B5.1 落地（主仓库 `473f5f6`）**，等 B5.2 接线 client 构造点；不改 `ChatClient.chat()` 签名（D14） | L1（配置可重写） |

### 第四梯队（跨模态合成，1 个）

| Mod | 职责 | 依赖 | 快照级别 |
| :--- | :--- | :--- | :--- |
| `visual-snapshot` | 结合时间 / 天气 / 真实上下文生成随手拍质感静物 | **需图像生成 API（L1 批准）** + 出站图片；**内核不内置生成后端** —— 走宿主**第 10 挂钩服务口** + C4' 出站管道；**主动出站强制 No-Anchor** | 待定 |

## 3. v0.2 本体范围（**不在 mod 内**，v0.2 施工）

见 `PLAN.md` §10.2 批次表。摘要：

| 批次 | 本体内容 |
| :--- | :--- |
| B1 | `PURIFY_INSTRUCTION` 迁 `app/prompts.py`（v6）+ S5.18 限制 1/2 + S5.21 CRLF + S5.23 孤立代理项 |
| B1' | `memory/` 独立 Git 保护补齐（仅 `deploy/**`，L1 轨道 A） |
| B2 = S7a | KV Cache 保序 + `<recent_sessions>`（CLI 退出 + QQ 网关停机路径） |
| B3 = S8 | 双通道原子化向量库（`event` + `glossary`，锚点路由保留） |
| B4 | `async_worker.py`（调度 + Git 自动提交 + M4 红线拦截后台输出）+ 主链路 Auto-Fallback（可配置槽位，当前生效 MiniMax-M4） |
| B5 | **宿主接口 8 挂钩**（7 + 推理闸门）+ `config/`·`modsdata/` 落地。**只做宿主，不实现任何 mod** |

**v0.2 不做、也不进 mod 的**：D15 字段重命名（见 §6）；`mods/` 目录暂不入公开仓库（§5.4）。

## 4. 状态

| 状态 | Mod |
| :--- | :--- |
| ✅ 宿主落地即可开工 | 第一梯队 5 个（**需 B5.2 落地**；B5.1 已完成） |
| ⏸ 等 v0.2 本体依赖 | `mood-state`、`inside-joke-lexicon`（等 B3）、`sleep-consolidation`（等 `human-state` + 写权限授权）、`shared-shelf`、`routine-keeper`、`heartbeat-mind`、`web-surfer`、`soul-evolution`、`model-backends`（**第 9 挂钩注册表已由 B5.1 落地**，等 B5.2 接线） |
| 🔒 需 L1 批准依赖 | `voice-note`（TTS）、`visual-snapshot`（图像 API）、`media-bridge` 代读（网络出口白名单）、`emoji-tone`（无新依赖，但等 v0.3 C0 能力协商） |
| ⛔ 阻塞中 | **全部** —— **B5.1 已完成**（主仓库 `473f5f6`，1232 passed / 1 skipped）；**B5.2**（`PLAN.md` §10.2.13，挂钩 1/2/5/6/8 + 接线）**未落地**；v0.3 能力协商（C0）未落地 |

## 5. 待裁决

1. `soul-evolution` 补丁注入位置：动态区（不破缓存、每轮多花 token）vs 单开缓存段。**L1 倾向动态区**（与「静态头部锁死」红线一致）。
2. `voice-note` / `visual-snapshot` 是否放开新依赖与外部 API（现行红线为「不新增依赖」）。**L1 倾向维持红线**。
3. ~~`media-bridge` 的 vision 通道~~ **已裁决（2026-12-12 用户拍板）**：**内核 v0.3 自带图片 / 表情包 / 语音直读**（Gemini 原生，走并列方法 `chat_rich()`，`chat()` 签名 D14 不改）→ `media-bridge` **不再需要 vision 通道**，职责改为**视频 / 链接 / 长文档代读**（依赖第 10 挂钩服务口 + 网络白名单）。
4. ~~`mods/` 何时入库~~ **已裁决（2026-12-12 用户拍板）：规范文档入库**（已从 `.gitignore` 移除）；mod 代码放主仓库 `mods/<name>/`，按批次走沙箱流水线，服务器 `git pull` 后保持默认关闭。
5. ~~`model-backends` 的宿主注册口~~ **已裁决（2026-12-12 用户拍板）：增设第 9 挂钩「模型后端注册口」** —— B5.1 做注册表（不碰 `app/llm.py`）、B5.2 接线 client 构造点；该 mod 按 mod 走，不再按内核立项。
6. `sleep-consolidation` 的写权限授权范围（写 `memories` / 推进 `active_cursor_id` / 折叠高水位）—— mod 立项时单独批。

## 6. 宿主侧遗留（非 mod 职责，仅归档）

| 项 | 状态 |
| :--- | :--- |
| **D15 字段重命名**（`api_keys.gemini` / `endpoints.gemini` / `models.main_chat` → 中性槽位名） | **不做**。会动 52 叶子契约并破坏本地 + 服务器两份 `config.yaml`；字段继续视为「主对话槽位」而非厂商绑定 |
| `config/`（mod 配置）与 `modsdata/`（mod 数据）目录落地 | 随 v0.2 **B5.1** 落地（`PLAN.md` §10.2.12 / §9.10 第 9 项）；**L1 轨道 A 前置已完成**（`.gitignore` + `config/mods/README.md`） |
| `raw_logs.jsonl` 长期膨胀（超 ~50 MB 按年分片，需改 `rawlog.py`） | 后续另开内核 Stage（`PLAN.md` §9.10 第 6 项） |
| 定时自动快照推送 | 后续可选增强（`PLAN.md` §9.10 第 5 项） |
