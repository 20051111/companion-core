# Companion-Core 工程规约与版本路线图（AGENTS.md v2）

## 1. 系统定位与核心原则
本系统是一个**单机运行、数据主权 100% 本地化**的长期 AI 伴侣后端。核心采用**“虚拟内存换页（35k 黄金窗口 + 15k 切块归档）+ 本地向量库 + 动态系统档案 + 双流异步代谢”**的极简架构，零重型框架依赖，聚焦解决长期对话中的三大痛点：**上下文腐烂（Context Rot）、人设漂移（Persona Drift）与延迟/成本失控**。

- **协议无关核心：** 所有交互收敛至单一入口 `handle_turn(text: str, media: list | None = None) -> list[str]`，终端 CLI、QQ 网关等仅作为薄适配器。
- **合规接入：** 默认使用 Google AI Studio 官方 API Key + 原生 `google-genai` SDK（前期 Free Tier 调试，正式期使用 Google AI Pro 附带每月 $10 Google Cloud Billing 抵扣金升入 Paid Tier 1）。严禁使用 CLI 子进程封装或第三方 OAuth 反代。
- **主对话协议可切（D15）：** `models.main_chat_protocol` 决定主对话走 `google`（原生 SDK，默认）还是 `openai`（任意 OpenAI 兼容 `/chat/completions` 端点：DeepSeek / OpenRouter / Ollama / vLLM / Google 自家的 OpenAI 兼容层等）。切 `openai` 时 `endpoints.gemini` 必填。此开关用于接其他 API 做对比测试；全模态直读（v0.3）仅在 `google` 协议下可用。
- **缓存优先：** 静态人设与档案锁死在上下文头部吃满 Prompt Cache；日常闲聊主循环默认不挂载任何工具 Schema。

---

## 2. 定型技术栈与多级模型路由（`config.yaml`）

| 任务角色 | 指定模型 / 引擎 | 调用时机 | 关键配置与职责边界 |
| :--- | :--- | :--- | :--- |
| **Main Chat** | **Gemini 4 Hydrogen**（默认）或任意 OpenAI 兼容模型（`main_chat_protocol: openai`） | 同步（主对话） | `google` 协议：原生 `google-genai` SDK，`system_instruction` 独占最高权重，**关闭 Thinking** 保秒回与全模态（图/音/视频）直读；`openai` 协议：走 `OpenAICompatClient`，`reasoning_effort="none"` + `extra_body.thinking.type="disabled"` 显式关 Thinking（严格服务商可设 `models.disable_thinking_kwargs: false` 关闭这两个参数） |
| **Fast Worker A（重文本代谢）** | **GLM-5.4** | 异步（换页/周期） | 显式关闭深度思考（`thinking: disabled` / `reasoning_effort: none`）；负责 15k 切块原子事实提纯与 `USER.md` 周期蒸馏合并 |
| **Fast Worker B（高频嗅探/灾备）** | **MiniMax-M4** | 异步每轮 / 熔断降级 | 显式关闭深度思考；负责每轮红线/黑话实时嗅探，并作为主对话 Auto-Fallback 灾备（降级时自动剥离非文本二进制流并附加文本提示） |
| **Embedding** | **BAAI/bge-m3** | 同步检索 & 异步入库 | 本地 CPU 运行 `fastembed`（或 `sentence-transformers`），编码为 L2 归一化向量存入 SQLite |

---

## 3. 目录结构

```text
companion-core/
├── AGENTS.md                   # 本工程规约文件
├── config.yaml                 # API Key、模型路由、窗口阈值（生产 35k/15k，调试可调低）与检索参数
├── memory/                     # 【独立 Git 仓库】程序自动修改前强制 git commit，随时可回滚
│   ├── SOUL.md                 # 性格底色、反讨好红线、认识论约束与短气泡 Few-Shot（手动维护）
│   ├── USER.md                 # 动态用户档案（严禁小模型全文重写，仅允许结构化区块更新）
│   └── raw_logs.jsonl          # 全量原始对话流水账（只增不改，带自增 msg_id、时间戳与 media_refs）
├── data/
│   └── episodic.db             # SQLite 单文件数据库（system_state 游标 + memories 向量表）
└── app/
    ├── core.py                 # 协议无关核心入口：handle_turn(text, media) -> list[str]
    ├── context_builder.py      # 三层漏斗记忆检索 + XML 缓存锁死拼装器
    ├── memory_pager.py         # 35k/15k 软硬对齐切块 + GLM-5.4 提纯 + 0.88 去重入库
    ├── async_worker.py         # [v0.2] MiniMax-M4 红线拦截、50 轮睡眠蒸馏、Git 自动提交
    ├── cli_chat.py             # [v0.1] 终端交互外壳 + 本地调试斜杠命令
    ├── heartbeat.py            # [v0.4] 独立主动唤醒守护进程（APScheduler / Cron）
    └── adapters/
        └── qq_gateway.py       # [v0.3] QQ Bot WebSocket / OneBot v11（防抖合并 + ||| 拆条队列）
```

---

## 4. 核心数据结构设计

### 4.1 原始对话日志（`memory/raw_logs.jsonl`）
每行一条 JSON，只增不改。多模态文件一律落盘，日志中**仅存路径与元信息，绝不存 Base64**：
```json
{"msg_id": 1, "ts": 1765082340, "role": "user", "text": "刚到家", "media_refs": []}
```

### 4.2 动态系统档案（`memory/USER.md`）
由 Python 代码按结构化区块精确维护（**严禁让小模型全文重写，防止压缩漂移**）：
```markdown
# USER PROFILE

## [Hard_Constraints]
<!-- 不可逆行为红线与偏好补丁，由后台实时拦截器追加，永久生效 -->
- 禁止使用心理咨询话术、反射式倾听套话或居高临下的说教口吻。
- 禁止客服式结尾诱导反问；日常闲聊禁用 Markdown 标题与编号列表。

## [Shared_Glossary]
<!-- 双方长期共识与私有概念词典，由周期蒸馏折叠写入 -->

## [Current_Context]
<!-- 近期生活与项目背景摘要 -->
```

### 4.3 SQLite 数据库 Schema（`data/episodic.db`）
```sql
-- 系统运行状态表（记录活跃窗口起点游标）
CREATE TABLE system_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL               -- 例如 active_cursor_id = "1024"
);

-- 情景原子事实表（存放从切出窗口中提炼的长期记忆）
CREATE TABLE memories (
    id TEXT PRIMARY KEY,
    fact_text TEXT NOT NULL,          -- 带强制日期戳的第三人称原子事实，如 "[2026-12-07] ..."
    embedding BLOB NOT NULL,          -- L2 归一化向量（bge-m3）
    category TEXT DEFAULT 'fact',     -- 枚举：'fact' | 'principle' | 'lesson'
    importance INTEGER DEFAULT 3,     -- 1~5 分权重
    created_at INTEGER NOT NULL,      -- 创建时间戳（秒）
    last_accessed INTEGER NOT NULL,   -- 最近召回时间戳（秒）
    access_count INTEGER DEFAULT 0    -- 累计召回次数（高频记忆抗衰减）
);
```

---

## 5. 同步主链路：`context_builder.py`（零额外 LLM 调用）

### 5.1 三层漏斗记忆检索（毫秒级本地计算）
1. **第一层：噪音拦截门**
   剔除空白符与标点后，若 `len(clean_text) <= 4`（如“早”“哈哈”“行”），直接跳过检索返回空列表。
2. **第二层：双通道语义检索（默认 Top-5，硬门槛 `CosineSim >= 0.55`）**
   将当前用户输入编码为 `user_vec`，低于 `0.55` 直接丢弃（宁缺毋滥）：
   - **近期通道（3 个名额）：**
     $$\text{Score} = 0.65 \cdot \text{CosineSim} + 0.20 \cdot \exp\left(-\frac{\Delta t}{30\text{ days} \times (1 + 0.2 \cdot \text{access\_count})}\right) + 0.15 \cdot \frac{\text{importance}}{5}$$
   - **远期拼图通道（2 个名额）：** 关闭时间衰减，仅按纯 `CosineSim` 排序，专门打捞数月前的远期伏笔。
3. **第三层：内存锚点意图路由**
   启动时预加载两组特征短句向量常驻内存，与 `user_vec` 点积匹配（`CosineSim >= 0.62` 触发）：
   - **回溯锚点**（如“上次那事怎么样了”“记得我之前提过吗”）：阈值放宽至 `0.45`，召回上限扩至 Top-8。
   - **决策/纠结锚点**（如“拿不准怎么选”“很纠结要不要做”）：额外执行一次 `WHERE category IN ('principle', 'lesson')` 定向查询。

### 5.2 XML 语义边界与 Prompt Cache 锁死拼装
1. **`system_instruction`（静态置顶，字节锁死吃满 Cache）：**
   包裹 `<soul>`（`SOUL.md`）与 `<user_profile>`（`USER.md`）。
2. **`History[1..N-1]`（活跃窗口）：**
   从 `raw_logs.jsonl` 读取 `msg_id > active_cursor_id` 的完整原始对话。
3. **`User[N]`（动态尾部注入）：**
   在最新一条用户消息前紧贴拼接 `<recalled_memories>`（本轮召回记忆）与 `<turn_context>`（当前精确时间戳 + 单行格式微锚点，在不破坏前置 35k 缓存的前提下对抗长对话人设衰减）。

---

## 6. 异步换页与代谢管线：`memory_pager.py` & `async_worker.py`

### 6.1 35k / 15k 软硬对齐切块与向量归档（虚拟内存换页）
- **触发条件：** 当活跃窗口（`msg_id > active_cursor_id`）累计 Token 达到 **35k**（`config.yaml` 可配置）时启动切块，目标切出最旧的约 **15k** 对话（保留约 20k 热对话防止断片）。
- **断点定位算法：**
  - **硬对齐：** 候选断点必须落在完整的 `(User, Assistant)` 轮次之间，严禁拆散单轮问答。
  - **软对齐：** 在最接近 15k 位置的 **±5 轮缓冲带**内，选取 `BoundaryScore` 最高的自然话题断层下刀：
    $$\text{BoundaryScore}(i) = 0.5 \cdot \min\left(\frac{\Delta t_i}{30\text{ min}}, 1.0\right) + 0.5 \cdot \big(1 - \text{CosineSim}(V_i, V_{i+1})\big)$$
- **提纯入库与去重覆盖：**
  - 切出的完整章节交给 **GLM-5.4** 提炼为带强制日期戳 `[YYYY-MM-DD]` 的第三人称原子事实，并标注 `fact` / `principle` / `lesson` 与 `importance`。
  - 写入 `episodic.db` 前计算向量相似度：若已存在 `CosineSim > 0.88` 的同主题旧记录，执行**状态覆盖更新**（更新内容与时间戳，防新旧认知冲突）；否则插入新记录。
  - 入库完成后推进 `active_cursor_id` 至断点处。

### 6.2 红线实时拦截与周期蒸馏（v0.2 接入）
- **红线拦截（MiniMax-M4）：** 每轮回复后异步扫描 `(User, Assistant)`，若用户明确纠正风格或下达禁令，输出结构化 JSON（如 `{"op": "ADD_CONSTRAINT", "text": "..."}`），Python 先执行 `git commit` 再确定性追加至 `USER.md` 的 `[Hard_Constraints]`。
- **周期睡眠蒸馏（GLM-5.4）：** 每满 50 轮或每日定时读取近期归档与 `USER.md`，将共识与私有黑话折叠写入 `[Shared_Glossary]` 与 `[Current_Context]`（修改前强制 `git commit`）。

---

## 7. 提示词与防幻觉工程规范（`SOUL.md` 编写准则）
参考 Anthropic 系统提示词工程模式，在 `SOUL.md` 中固化以下规则：
1. **反讨好与反依赖红线：** 禁用“反射式倾听”共情套话、禁用客服式结尾诱导反问、闲聊禁用 Markdown 标题与编号列表。
2. **认识论边界约束（Epistemic Rules）：** 检索不到或记不清的细节必须诚实承认遗忘，严禁概率猜测或顺话茬脑补。
3. **动机解释 + `<example>` Few-Shot：** 用即时通讯场景说明替代抽象形容词，底部附 3～4 组带 `|||` 拆条的真实短气泡范例直接定调。

---

## 8. 分阶段工程路线图（v0.1 → v0.5）

### v0.1：伪无限上下文底座（当前起步）
- **目标：** 在终端（`pi`）跑通 `handle_turn` + `35k/15k` 换页 + GLM-5.4 提纯 + `bge-m3` 三层漏斗检索 + XML 缓存锁死拼装。
- **开发期提效设计：**
  - `config.yaml` 支持临时将窗口阈值调低（如 `1500 / 600`），5～8 轮即可实测换页与召回。
  - `cli_chat.py` 内置四个本地调试斜杠命令（不发给模型）：
    - `/stats`：查看当前活跃窗口 Token 数、`active_cursor_id`、`episodic.db` 记忆条数。
    - `/evict`：手动强制触发一次切块归档，单步验证断点算法与 GLM-5.4 提纯质量。
    - `/search <关键词>`：直接运行 `bge-m3` 漏斗检索并打印召回结果与相似度分数。
    - `/prompt`：打印本轮实际拼装发送的上下文结构，检查头部锁死与尾部挂载。

### v0.2：异步代谢闭环与高可用（补齐 1+1+4）
- 接入 **MiniMax-M4** 每轮红线实时拦截与 **GLM-5.4** 50 轮睡眠蒸馏。
- `memory/` 初始化独立 Git 仓库，自动修改 `USER.md` 前强制 `git commit`。
- 实现主链路 Auto-Fallback（Gemini 异常时无缝降级至 MiniMax-M4，并自动处理非文本模态降级）。

### v0.3：QQ 通信网关与全模态拟人层
- 新增 `adapters/qq_gateway.py`（官方 QQ Bot WebSocket 或 OneBot v11 / NapCatQQ），内部直调 `handle_turn`。
- 实现 **2.5s 输入防抖合并（Debounce）** 与 **`|||` 拆条拟人延迟发送队列**。
- 打通图片、语音、短视频二进制流直传 Gemini 多模态接口（免外挂 ASR/VLM），同时落盘写入 `media_refs`。
- 切换至 Paid Tier 1，日志监控每轮 Prompt Cache 命中率。

### v0.4：异步主动唤醒（Active Heartbeat）
- 新增独立守护进程 `app/heartbeat.py`（APScheduler / Cron），与主对话循环完全解耦。
- 结合 `raw_logs.jsonl` 静默时长与 `episodic.db` 近期高权重事件，通过免打扰与触发阈值判断后，单向推送破冰消息并写入日志。

### v0.5：受控数字生活环境（Headless Docker + MCP）
- 弃用完整桌面 GUI 虚拟机，采用轻量级无头 Docker 沙箱 + MCP 协议挂载三个原子工具：`bash`、`filesystem`（容器内独立持久化 `/home`）、`Playwright`（网页转 Markdown 省 Token，`screenshot` 经 QQ 图片通道发出）。
- **缓存保护路由：** 日常闲聊主循环绝不加载工具 Schema；仅在显式指令触发或 `heartbeat.py` 巡检时，由独立执行链路动态唤醒沙箱并将精简结果回写。