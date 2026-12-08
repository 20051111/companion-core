# Companion-Core 实施计划（PLAN.md）

> 本文件由 **L1 架构总师** 维护。**L2 运行期间本文件只读**（L2 勾选里程碑时除外，需与 L1 错开）；L3 永不修改本文件。
> 规约来源：`ARCHITECTURE.md`（技术栈/公式/Schema/XML 规范）+ `./AGENTS.md`（路径、命令、目录红线、测试隔离、5 条架构红线）。
> 纪律来源：`~/.pi/agent/AGENTS.md` + `three-layer-pipeline-lessons` skill。

---

## 0. 当前阶段：v0.1 伪无限上下文底座

### 0.1 范围（做）
终端 CLI 跑通：`handle_turn` + `35k/15k` 换页 + GLM-5.4 提纯 + `bge-m3` 三层漏斗检索 + XML 缓存锁死拼装 + 4 个本地调试斜杠命令。

### 0.2 范围（不做，留给后续版本）
| 版本 | 内容 |
| :--- | :--- |
| v0.1（收尾补丁 S5.21 / S5.22 / S5.23 / S5.24） | 输出拆条兜底（`\n{2,}` → `\|\|\|` + `.strip()` + 去空）；归档备份与 `/evict` 强制执行（`window.archive_backups` 默认 5）；归档配对档案（提纯可追溯，便于调 prompt）；噪音门误伤中文短词修复；均 S6 前落地 |
| **v0.1.5（S5.25）** | **QQ 网关接入与 Windows 服务器首次部署**：新建 `app/adapters/qq_gateway.py` + 入口 `app/qq_bot.py`，经 `TurnCoordinator` 投递；管理员只读斜杠命令；`memory/` 独立 Git + 计划任务自动 commit（从 v0.2 提前）；`config.yaml` 改回生产阈值；服务化包裹。目的：让 v0.2 起的 Stage 在真实长期在线环境里验证，部署工作全在本地做完 |
| v0.2（S7a / S8） | 上下文生命周期与记忆管线升级：**S7a** KV Cache 保序校验（取消 SOUL/USER 的 xml_escape）+ `<recent_sessions>` 近况摘要（退出时触发，不依赖状态机）；**S8** 双通道原子化向量库（`events` + 豁免衰减 `glossary`，同表加 `channel` 列）；MiniMax-M4 红线拦截、`async_worker.py`、主链路 Auto-Fallback |
| v0.3（S9 → S7b） | 睡眠状态机网关（全局单例锁、`AWAKE`/`SLEEPING`、`set_presence`、`pending_inbox` 防抖层阻塞队列）+ QQ 侧睡眠阻塞接入；S7b 睡眠节律日结 & `<mood_momentum>` & 日内高水位安全阀；`\|\|\|` 拆条延迟节奏调优、全模态直传、Paid Tier |
| v0.4（S10） | 真实世界信号流（浙江天气/跑步/PC 深夜活跃暗线 + 真实 RSS/独立音乐源，替代假事件池）、`heartbeat.py` 主动唤醒 |
| v0.5 | Headless Docker + MCP 工具沙箱 |

**v0.1 明确排除**：不写 `async_worker.py`、不写 `heartbeat.py`、不写 `adapters/`、**不自动修改 `USER.md`**（v0.1 只读它拼进 `system_instruction`）、不做多模态二进制直传（`media` 参数保留签名，v0.1 仅落盘路径并原样忽略）。

### 0.3 v0.1 模块增补（对 `ARCHITECTURE.md` §3 目录的补充）
`ARCHITECTURE.md` §3 未列出但 v0.1 必需的新模块，职责如下（**L2 拆单时以此为准，不得再自创模块名**）：

| 文件 | 职责 |
| :--- | :--- |
| `app/config.py` | 加载 `config.yaml` → 冻结 dataclass；相对路径一律相对 `<repo_root>` 解析；缺字段/类型错必须显式抛错，禁止静默默认值兜底 API Key |
| `app/llm.py` | 统一聊天客户端协议 `ChatClient` + 三个实现：`GeminiClient`（google-genai）、`OpenAICompatClient`（GLM-5.4 / MiniMax-M4）、`FakeClient`（测试）。**所有实现必须在调用参数中显式关闭 Thinking**。**由 Stage 1.5 落地**（S2 / S4 / S5 的 `FakeClient` 注入全部依赖本 Stage） |
| `app/embedder.py` | `Embedder` 协议 + `FastEmbedEmbedder`（bge-m3，CPU）+ `FakeEmbedder`（确定性 hash 向量，固定维度，L2 归一化） |
| `app/store.py` | `data/episodic.db` 的 Schema 初始化、`memories` CRUD、`system_state` 游标读写、全表向量余弦检索 |
| `app/rawlog.py` | `memory/raw_logs.jsonl` 只增追加（自增 `msg_id`）、活跃窗口读取（`msg_id > active_cursor_id`） |
| `pytest.ini` | 注册 `integration` marker + `testpaths = tests` |
| `config.example.yaml` | 唯一允许入库的配置模板（真实 `config.yaml` 被 `.gitignore` 忽略）。**已由 L1 落地**，字段结构为 S0 的实现契约，**不在任何 Stage 白名单内**，L2/L3 不得改动；需增删字段 → 停手上报 |

> `.gitignore` 已由 L1 在建仓时落地（提交 `c71cdc3`），**不在任何 Stage 白名单内**，L2/L3 不得改动。

> `ARCHITECTURE.md` §3 待 L1 在 v0.1 收尾时同步补入上述条目（本次不改，避免与 L2 施工冲突）。

---

## 1. L1 定型架构决策（v0.1 不可再议，L2/L3 不得自行改）

| # | 决策 | 理由 |
| :--- | :--- | :--- |
| D1 | **Token 估算口径** = 本地 `tiktoken` `cl100k_base` 离线估算，仅用于 35k/15k 阈值触发与断点定位；`config.yaml` 可切 `token_estimator`。**禁止**为估算发起网络 `count_tokens` | 同步主链路必须零额外 LLM/网络调用（`ARCHITECTURE.md` §5） |
| D2 | **依赖注入**：所有外部依赖（聊天客户端、embedder、时钟、随机源）一律通过构造函数注入，禁止模块级全局单例；时钟用 `Callable[[], int]` 注入以便测试时间衰减 | 测试隔离铁律（`./AGENTS.md` §3）与可复现断言 |
| D3 | **模型名不硬编码**：`main_chat` / `fast_worker_a` / `fast_worker_b` 的模型标识一律从 `config.yaml` 读取。**禁止在任何代码或任务单里编造/猜测模型 ID**；真实可用性由 S6 integration 阶段实测确认 | 全局铁律「禁止虚构模型名」 |
| D4 | **提纯输出契约**：GLM-5.4 必须返回 JSON 数组，元素 `{"fact": "[YYYY-MM-DD] 第三人称原子事实", "category": "fact\|principle\|lesson", "importance": 1..5}`；解析失败**重试 1 次**，仍失败则整体放弃本次换页（见 S4 回滚不变量） | 防半成品入库污染向量库 |
| D5 | **向量存储与检索**：`embedding` 以 `float32` 原始字节 BLOB 存入 SQLite；检索时全表载入 + numpy 余弦（v0.1 记忆量级 ≤10⁴，无需 ANN 索引） | 零重型依赖；`<repo_root>/AGENTS.md` 明确 embedding 为 L2 归一化向量 |
| D6 | **切块失败回滚**：提纯/入库任一步失败 → 不推进 `active_cursor_id`、不写入 `memories`、不留半条记录（单事务） | 保证「活跃窗口 + 向量库」始终一致 |
| D7 | **v0.1 不触碰 `memory/` Git**：`memory_pager` 只写 `data/episodic.db`；`raw_logs.jsonl` 只增追加；`USER.md` / `SOUL.md` 由用户手写，v0.1 只读 | `USER.md` 自动维护属 v0.2 |
| D8 | **`handle_turn` 返回值** = `list[str]`，按 `\|\|\|` 拆分后的气泡列表；v0.1 的 `cli_chat.py` 逐条打印（v0.3 再加延迟队列） | 契约与 `ARCHITECTURE.md` §1 一致 |
| D9 | **日志统一 stdlib `logging`**：模块内一律 `logging.getLogger(__name__)`；级别/格式/落盘路径全读 `config.logging`；**禁止**引入 loguru / structlog 等第三方日志库；**禁止**用 `print` 做日志（`cli_chat.py` 面向用户的交互输出除外） | 零重型依赖；避免各 Stage 各写一套 |
| D10 | **`media` 口径（v0.1）**：`media` 形参 = **已落盘本地文件的路径列表**（`list[str]`，相对 `<repo_root>` 或绝对路径）；`core` 只把路径原样写入 `media_refs`，**不读取文件内容、不上传、不解析、不做模态识别**；`None` 与 `[]` 语义等价。真实二进制直传属 v0.3 | 防止 S5 的 L3 自行猜测语义；守住「日志禁存 Base64」红线 |
| D11 | **时区口径**：`ts` 字段恒为秒级 Unix UTC 时间戳（与时区无关）；而 `fact_text` 的 `[YYYY-MM-DD]` 日期戳与 `<turn_context>` 里的当前时间展示，一律按 `config.timezone`（IANA 名）**本地时区**生成 | 避免跨零点归档日期漂移一天 |
| D12 | **assistant 日志行内容** = **模型原始返回**（含 `\|\|\|` 分隔符，未拆条、未 strip）；`handle_turn` 的 `\|\|\|` 拆条只作用于返回值，**不回写日志** | 保障「只增不改 + 可完整回放」；v0.3 拆条队列不污染流水账 |
| D13 | **`estimate_tokens()` 唯一归属 = `app/memory_pager.py`**：模块级函数 `estimate_tokens(text: str) -> int`，编码名读 `config.window.token_estimator` / `config.window.tiktoken_encoding`（D1：本地离线，禁止网络 `count_tokens`）。S4 触发判定与 S5 `/stats` 一律 `from app.memory_pager import estimate_tokens` 复用；**`context_builder.py` / `core.py` / `cli_chat.py` 禁止自行实现 token 估算** | 防止 35k 口径在两处各写一份导致阈值漂移；S3 拼装本身不需要 token 数 |
| D14 | **统一聊天调用签名**：`ChatClient.chat(*, system_instruction: str, history: list[dict], user_text: str) -> str`；主对话与 GLM 提纯共用同一入口（提纯时 `history=[]`、`system_instruction` = 提纯指令）。`history` 元素为 `{"role": "user" 或 "assistant", "text": str}`，v0.1 忽略 `media_refs` | S4 / S5 都要调 LLM，签名不定死则 L3 各自发明、必致返工 |
| D15 | **主对话协议可切**（S2.5 落地）：`models.main_chat_protocol ∈ {"google", "openai"}`。`google` = 原生 `google-genai`（默认，全模态直读）；`openai` = 任意 OpenAI 兼容 `/chat/completions`（此时 `endpoints.gemini` 必填，空则 `ConfigError`）。**字段名沿用 `api_keys.gemini` / `endpoints.gemini` / `models.main_chat`**，将其视为「主对话槽位」而非厂商绑定，v0.2 再统一重命名（改字段名会动 S0 的 39 叶子契约，不在 v0.1 做） | 用户需要接其他 API 做对比测试；保持最小改动面 |
| D16 | **关 Thinking 参数可关**（S2.5 落地）：`models.disable_thinking_kwargs: bool = true`。`OpenAICompatClient` 在 `true` 时照传 `reasoning_effort="none"` + `extra_body={"thinking": {"type": "disabled"}}`；`false` 时两者都不传（供拒绝未知字段的严格服务商）。`GeminiClient` 不受此开关影响（`thinking_budget=0` 是 SDK 原生字段） | 不同 OpenAI 兼容实现对未知字段客忍度不一，不改代码就能绕过 |

---

## 2. Stage 拆解与验收断言

> 通用规则：
> - 每 Stage 一个 `.task.<RunTag>.tmp`，**L3 单并发串行**，相邻任务间隔 `sleep 5`。
> - 每 Stage 验证命令统一为 `<verify_cmd>`：
>   `cd "C:/Users/Danil/Desktop/合集/LLM/伴侣" && .venv/Scripts/python.exe -m pytest -q -m "not integration" && .venv/Scripts/python.exe -m py_compile app/*.py`
> - 单测一律 `tmp_path` 隔离，**严禁读写根目录 `memory/` 与 `data/episodic.db`**。
> - 断言必须包含**独立于实现的不变量**（守恒/单调/边界/幂等），不得只写「等于某数」。
> - 遇任务单与规约矛盾、公式与断言互相推不出、需触碰白名单外文件 → **立即停手上报**，不得自行改任务单或改规约。
> - **Stage 依赖顺序（不可跳序）**：S0 → S1 → **S1.5** → S2 → S3 → S4 → S5 → S6。RunTag 中 Stage 记为 `S1.5`，对应流水线文件名为 `.stage1_5_run.sh` / `.stage1_5_prompt.txt` / `.stage1_5_run.log`。
> - **L1 规约修订提交的判定**：L1 在拉起 L2 之前对 `PLAN.md` / `AGENTS.md` / `.gitignore` / `requirements.txt` 的修订提交属**本线提交**；全局铁律 §4.1 单仓库锁自检第 4 项（10 分钟内有提交）命中时，须核验 `git log -1` 的作者与内容确认为本线 L1 规约修订后方可放行，并在汇报中显式标注「本线 L1 提交，非并行冲突」。

### Stage 0 — 骨架、配置与隔离基线
- **白名单**：`app/__init__.py`、`app/config.py`、`pytest.ini`、`tests/__init__.py`、`tests/conftest.py`、`tests/test_config.py`
- **前置已由 L1 落地（不在白名单、不得改动）**：`config.example.yaml`、`.gitignore`
- **验收断言**
  1. **字段契约（39 个叶子，口径钉死）**：`config.example.yaml` 的叶子字段**恰好 39 个** = 37 个标量 + `retrieval.anchor_phrases` 下的 **2 个列表字段** `recall` / `decision`（在 `app/config.py` 中建模为嵌套冻结 dataclass `AnchorPhrases(recall: tuple[str, ...], decision: tuple[str, ...])`；**6 条锚点短句是元组元素，不计入叶子**）。顶层 9 组：`paths` / `api_keys` / `endpoints` / `models` / `window` / `retrieval` / `pager` / `logging` / `timezone`。模板叶子集合与 `app/config.py` 冻结 dataclass 的字段集合**逐项双向相等**（模板多字段或少字段均失败）。注意：`config.py` 只能反映结构，**不得**复制模板里的阈值字面量作为代码默认值。
  2. **关键阈值断言（全量，无遗漏）**：`paths.memory_dir="memory"`、`paths.db_path="data/episodic.db"`、`api_keys.gemini`/`glm`/`minimax` 均为空串、`endpoints.gemini`/`glm`/`minimax` 均为空串、`models.main_chat`/`fast_worker_a`/`fast_worker_b` 均为空串、`models.embedding="BAAI/bge-m3"`、`window.hard_limit_tokens=35000`、`window.evict_target_tokens=15000`、`window.token_estimator="tiktoken"`、`window.tiktoken_encoding="cl100k_base"`、`retrieval.noise_gate_max_len=4`、`retrieval.sim_threshold=0.55`、`retrieval.top_k_recent=3`、`retrieval.top_k_far=2`、`retrieval.anchor_threshold=0.62`、`retrieval.recall_anchor_sim_threshold=0.45`、`retrieval.recall_anchor_top_k=8`、`retrieval.recency_half_life_days=30`、`retrieval.access_count_boost=0.2`、`retrieval.weight_sim=0.65`、`retrieval.weight_recency=0.20`、`retrieval.weight_importance=0.15`、`retrieval.anchor_phrases.recall == ("上次那事怎么样了", "记得我之前提过吗", "之前说的那个")`、`retrieval.anchor_phrases.decision == ("拿不准怎么选", "很纠结要不要做", "不知道该选哪个")`、`pager.boundary_buffer_turns=5`、`pager.boundary_gap_cap_seconds=1800`、`pager.dedup_threshold=0.88`、`pager.purify_max_retries=1`、`pager.categories == ("fact", "principle", "lesson")`、`logging.level="INFO"`、`logging.format="%(asctime)s %(levelname)s %(name)s %(message)s"`、`logging.file=""`、`timezone="Asia/Shanghai"`。
  3. **权重守恒不变量**：`retrieval.weight_sim + weight_recency + weight_importance == 1.0`（±1e-9）。
  4. 缺失必填字段（键不存在，如 `api_keys.gemini` 整个键缺失）→ 抛 `ConfigError`，**不得**回落到空串或环境变量硬编码兜底。**空串口径**：模板中 `api_keys.*` / `endpoints.*` / `models.main_chat|fast_worker_a|fast_worker_b` 的空串 = 「尚未提供」，S0 阶段允许加载（仅做结构校验）；但用空串 key 构造任何真实聊天客户端必须抛 `ConfigError`（见 S1.5 断言 4）。
  5. 类型错误（如 `window.hard_limit_tokens: "35k"`）→ 抛 `ConfigError`；`retrieval.sim_threshold: 1.5`（越界）→ 抛 `ConfigError`。
  6. 所有相对路径（`memory/`、`data/episodic.db`）解析结果 == `<repo_root>/<相对路径>`，且与 cwd 无关（在 `tmp_path` 下 `chdir` 后结果不变）。
  7. **零网络阻断**：`tests/conftest.py` 提供 autouse fixture，monkeypatch `socket.socket.connect` / `socket.socket.connect_ex` / `socket.create_connection` / `socket.getaddrinfo` 抛 `RuntimeError("network disabled in unit tests")`；并有一个哨兵测试自证该阻断生效（尝试 `socket.create_connection` 必须抛错）。`<verify_cmd>` 全绿即证明零真实网络。
  8. 仓库洁净度：`git status --short` 无 `config.yaml` / `memory/` / `data/` / `.venv/` 条目（只读核验，不修改 `.gitignore`）。
- **停手上报条件**：需要增删 `config.example.yaml` 字段（属 L1 契约变更）；字段命名与 `ARCHITECTURE.md` 描述冲突。

### Stage 1 — 原始日志与 SQLite 存储
- **白名单**：`app/rawlog.py`、`app/store.py`、`tests/test_rawlog.py`、`tests/test_store.py`
- **验收断言**
  1. **Schema 一致性**：对 `tmp_path` 新建库执行 `PRAGMA table_info(memories)`，列名与类型逐项等于 `ARCHITECTURE.md` §4.3（`id TEXT PK`、`fact_text TEXT NOT NULL`、`embedding BLOB NOT NULL`、`category TEXT DEFAULT 'fact'`、`importance INTEGER DEFAULT 3`、`created_at INTEGER NOT NULL`、`last_accessed INTEGER NOT NULL`、`access_count INTEGER DEFAULT 0`）；`system_state` 仅有 `key`/`value` 两列且 `key` 为 PK。
  2. **只增不改不变量**：追加 N 条后重读，前 N 行的**原始字节**与追加前完全一致（逐行 `bytes` 相等）。
  3. `msg_id` 严格连续自增（1..N），并发/重复追加后仍无空洞、无重复（幂等性：同一进程重复打开文件后下一个 id 仍为 N+1）。
  4. **禁 Base64**：写入内容含 `data:` URI 或 `base64,` 前缀时必须抛错拒绝（不是静默截断）；`media_refs` 元素必须是本地路径字符串。
  5. **D10 不读文件**：写入 `media_refs` 时**不得打开/读取被引用的文件**（monkeypatch `builtins.open` / `io.open` 为哨兵，断言调用计数 == 0），路径原样落盘。
  6. `category` 写入非枚举值 → 抛错；`importance` 越界（0 或 6）→ 抛错。
  7. `embedding` 读回向量与写入向量的 L2 范数差 ≤ 1e-6、维度一致、`float32` 往返无精度漂移（`np.allclose(rtol=1e-6)`）。
  8. 游标读写：`set_active_cursor(k)` 后 `active_window()` 返回的集合恰好是 `msg_id > k`（边界：k=最大 id → 空集；k=0 → 全集）。
- **停手上报条件**：Schema 与 §4.3 有任何出入（例如需要新增列）。

### Stage 1.5 — LLM 客户端协议与 Fake 注入
- **白名单**：`app/llm.py`、`tests/test_llm.py`
- **前置**：S0、S1 完成（`app/llm.py` 只依赖 `app/config.py`）。**S2 / S4 / S5 的 `FakeClient` 注入全部依赖本 Stage，不得跳过。**
- **验收断言**
  1. **协议形状（D14）**：`app/llm.py` 暴露 `ChatClient` 协议，方法签名恒为 `chat(*, system_instruction: str, history: list[dict], user_text: str) -> str`（`history` 元素为 `{"role": "user" 或 "assistant", "text": str}`，v0.1 忽略 `media_refs`）；`GeminiClient` / `OpenAICompatClient` / `FakeClient` 三者均满足该签名（用 `inspect.signature` 断言参数名、顺序与 keyword-only 形态，不依赖具体继承关系）。
  2. **显式关闭 Thinking（`AGENTS.md` §4.3 红线）**：用 monkeypatch 假 SDK / 假 HTTP 捕获 `GeminiClient` 与 `OpenAICompatClient` 实际发出的调用参数，断言其中**存在且为关闭值**的 thinking 字段（字段名由实现选定，如 `thinking_config.thinking_budget == 0` / `reasoning_effort == "none"` / `thinking: disabled`，但必须显式出现）；参数中缺失该字段或为开启值 → 测试失败。
  3. **`FakeClient` 语义**：构造时注入预设响应序列；`calls` 计数随每次 `chat()` 精确 +1；同一预设响应重复调用返回**逐字节相同**的字符串；预设响应耗尽后再调用必须抛错，**不得**返回空串或 `None`。
  4. **零网络与无 key 拒绝**：`FakeClient` 全路径不触碰 socket（conftest 网络阻断不触发）；`GeminiClient` / `OpenAICompatClient` 在对应 `api_keys.*` 为空串时**构造即抛 `ConfigError`**，不得静默用空 key 发请求。
  5. **D3 模型名不硬编码**：三个客户端的模型标识全部来自 `config.models.main_chat` / `fast_worker_a` / `fast_worker_b`；`grep` 级断言 `app/llm.py` 内不出现任何具体模型名字面量（`FakeClient` 除外）。
  6. **D9 日志纪律**：`app/llm.py` 内不得出现 `print(`；不得 import loguru / structlog / logbook。
- **停手上报条件**：需要变更 `chat()` 统一签名（属 D14 契约变更）；所选 SDK 的 thinking 关闭无法在调用参数层表达（需改用其它机制）。

### Stage 2 — Embedding 与三层漏斗检索
- **白名单**：`app/embedder.py`、`app/retrieval.py`、`tests/test_embedder.py`、`tests/test_retrieval.py`
- **前置**：S0、S1、**S1.5** 完成（`FakeClient` 来自 `app/llm.py`）
- **验收断言**
  1. `FakeEmbedder`：同文本两次编码**逐位相同**；不同文本向量 L2 范数 == 1（±1e-6）；输出维度 == 声明维度。
  2. **噪音门边界**：清洗后长度 4 → **不检索**、返回空列表；长度 5 → 触发检索（严格按 `<= 4` 判定，见 ARCHITECTURE §5.1；原文前半句笔误已由 L2 在 §4 登记）；纯标点/空白 → 视为长度 0 → 不检索。
  3. **硬门槛边界**：构造相似度 0.54 的候选 → 不召回；0.56 → 召回（用受控向量直接构造，阈值来自 config 而非硬编码）。
  4. **近期通道公式复算**：对固定输入，用独立脚本按 `ARCHITECTURE.md` §5.1 公式算出期望 Score，与实现输出逐条比对，绝对误差 ≤ 1e-6；并断言 `Δt` 增大 → Score **单调不增**（`access_count` 固定时）。
  5. **抗衰减不变量**：`access_count` 更高的同相似度记忆，在相同 `Δt` 下 Score 更高。
  6. **远期通道关闭时间衰减**：同一条记忆改变 `created_at`（Δt 相差 365 天）→ 远期通道排序与分数**完全不变**。
  7. **名额上限**：近期 ≤3、远期 ≤2，合计 ≤5；候选不足时不补位、不重复。
  8. **回溯锚点**：命中时阈值放宽到 0.45、上限扩到 8（构造 0.46 候选断言被召回；未命中时该候选不被召回）。
  9. **决策锚点**：命中时**额外**执行一次 `category IN ('principle','lesson')` 查询，且该查询结果与常规双通道结果**按 id 去重**后合并（不变量：无重复 id）。
  10. 检索全流程**零网络、零 LLM 调用**（注入的 FakeClient 调用计数 == 0）。
- **停手上报条件**：§5.1 公式与上述断言互相推不出；锚点短句需增删（属规约变更）。

### Stage 3 — XML 语义边界与缓存锁死拼装
- **白名单**：`app/context_builder.py`、`tests/test_context_builder.py`
- **验收断言**
  1. **头部字节锁死不变量**：连续两轮（不同时间戳、不同召回结果）调用，`system_instruction` 字符串**逐字节相等**；且不含 `recalled_memories` / `turn_context` / 任何 ISO 时间戳正则 `\d{4}-\d{2}-\d{2}T\d{2}:\d{2}`。
  2. `system_instruction` 中 `<soul>` 与 `<user_profile>` 标签各出现且仅出现一次、正确闭合，内容分别等于 `SOUL.md` / `USER.md` 全文。
  3. **挂载位置不变量**：`<recalled_memories>` 与 `<turn_context>` 出现在**最后一条 user 消息之前且紧贴**（两者与该 user 文本之间无其他 history 消息）。
  4. **History 边界**：`msg_id <= active_cursor_id` 的消息**一条也不出现**；`msg_id > cursor` 的**全部出现且顺序不变**（边界：cursor=0 全量；cursor=最大 id → history 为空）。
  5. 无召回时 `<recalled_memories>` 内容为空标签或省略，但**头部仍逐字节不变**（不得因召回为空而改写头部）。
  6. 所有 XML 标签闭合（用 `xml.etree` 解析整体包裹后不抛异常；标签名集合 ⊆ {soul, user_profile, recalled_memories, turn_context}）。
  7. 拼装过程零网络、零 LLM 调用。
- **停手上报条件**：为满足缓存锁死必须改动 `system_instruction` 组成（触碰 `AGENTS.md` §4.4 红线）。

### Stage 4 — 35k/15k 换页与提纯入库
- **白名单**：`app/memory_pager.py`、`tests/test_memory_pager.py`
- **前置**：S0、S1、S1.5、S2 完成（提纯调用 `app/llm.py` 的 `ChatClient`；去重与断点评分用 `app/embedder.py`）
- **D13 归属**：`estimate_tokens(text: str) -> int` **唯一定义在 `app/memory_pager.py`**（模块级函数，编码名读 `config.window.token_estimator` / `tiktoken_encoding`）；本 Stage 触发判定与 S5 `/stats` 一律 import 复用，其他模块禁止重复实现。
- **验收断言**
  1. **硬对齐不变量（最高优先级）**：任意输入下，切出集合必须是「完整 `(User, Assistant)` 轮次」的前缀——断言：切出消息数为偶数、且每对 `(user, assistant)` 的 `msg_id` 在原序列中相邻、且 user/assistant 角色严格交替。
  2. **软对齐公式复算**：`BoundaryScore` 用独立脚本按 §6.1 公式复算，逐候选误差 ≤ 1e-6；断言 `Δt=0 且相邻向量相同` 时 Score == 0（边界值），`Δt ≥ 30min` 时时间项 == 1.0（饱和上限）。
  3. **缓冲带边界**：最优断点必须落在「最接近 15k 位置 ±5 轮」之内；构造一个缓冲带外的高分候选，断言**不被选中**。
  4. **触发与目标**：活跃窗口 token < 35k → 不触发（幂等：连续调用两次，第二次无副作用、无新记录、游标不变）；≥35k → 触发，切出量落在 `[15k - 单轮最大 token, 15k + 单轮最大 token]` 容差内（容差来源：硬对齐禁止拆轮，最小切出粒度为 1 轮）。
  5. **提纯契约**：注入返回合法 JSON 的 FakeClient → 每条入库 `fact_text` 匹配 `^\[\d{4}-\d{2}-\d{2}\] `；`category ∈ {fact, principle, lesson}`；`importance ∈ [1,5]`。
  6. **D11 跨日边界**：注入两个时刻——`config.timezone` 本地 23:30 与次日 00:30——断言生成的日期戳**跨日**（且分别等于本地日期，而非 UTC 日期）。
  7. **解析失败重试**：FakeClient 第一次返回非法 JSON、第二次合法 → 恰好调用 2 次且入库成功；两次都非法 → **零入库、游标不变、库内记录数不变**。
  8. **去重边界**：与已有记录相似度 0.881 → 覆盖更新（记录条数不变、`fact_text` 更新、`last_accessed` 刷新）；0.879 → 插入新记录（条数 +1）。
  9. **游标推进一致性**：换页成功后 `active_cursor_id` == 断点处最后一条被切出消息的 `msg_id`；此后 `active_window()` 的 token 数回落到约 20k 量级（断言 < 35k 且 > 15k）。
  10. **事务原子性**：入库中途注入异常（FakeStore 抛错）→ `memories` 条数、游标、`raw_logs.jsonl` 三者**全部回到操作前状态**。
  11. 换页过程除 GLM-5.4 提纯外零其他 LLM 调用；`USER.md` / `SOUL.md` 文件在换页前后**字节不变**。
- **停手上报条件**：§6.1 断点算法无法同时满足「硬对齐」与「±5 轮缓冲带」；提纯 JSON 契约需变更。

### Stage 5 — `handle_turn` 与终端外壳
- **白名单**：`app/core.py`、`app/cli_chat.py`、`tests/test_core.py`
- **前置**：S0、S1、S1.5、S2、S3、S4 全部完成
- **D13 复用**：`/stats` 的活跃窗口 token 数必须 `from app.memory_pager import estimate_tokens`，**禁止**在 `core.py` / `cli_chat.py` 内另写一份。
- **验收断言**
  1. **签名契约**：`inspect.signature(handle_turn)` 参数为 `(text: str, media: list | None = None)`，返回 `list[str]`；`media=None` 与 `media=[]` 行为一致。
  2. **`|||` 拆条**：FakeClient 返回 `"a|||b|||c"` → 返回 `["a","b","c"]`；返回无分隔符文本 → 长度为 1 的列表；空段被丢弃（`"a|||||b"` → `["a","b"]`）。
  3. **日志双写**：一次 `handle_turn` 后 `raw_logs.jsonl` 恰好新增 2 行，角色依次为 `user` / `assistant`，`msg_id` 连续，`user` 行 `text` 等于入参原文（**不得**把 `<recalled_memories>` 等拼装内容写进日志）；**D12**：`assistant` 行 `text` == 模型原始返回（含 `\|\|\|`，未拆条、未 strip），而返回值已拆条。
  4. **D10 media 落盘**：传入 `media=["memory/media/a.png"]` → `user` 行 `media_refs == ["memory/media/a.png"]`（原样，不读文件）；`media=None` 与 `media=[]` → `media_refs == []`。
  5. **主链路零额外 LLM 调用**：一次 `handle_turn` 中 FakeClient 调用次数 == 1（换页未触发时）；注入的 FakeEmbedder 只做本地编码。
  6. **D9 日志纪律**：`app/` 下除 `cli_chat.py` 外不得出现 `print(`（`grep` 级断言）；不得 import 第三方日志库（loguru / structlog / logbook）。
  7. **换页挂载点**：注入「窗口已满」状态时，`handle_turn` 在**本轮回复落盘之后**触发换页，且换页失败不影响本轮返回值（返回值与日志双写仍完整）。
  8. **CLI 斜杠命令不发模型**：`/stats`、`/search <kw>`、`/prompt` 三个命令执行后 FakeClient 调用计数**增量为 0**；`/evict` 只保证主链路调用增量为 0（它按 ARCHITECTURE §8 定义本就要触发 GLM 提纯，未超阈值时提纯也为 0——原文笔误已由 L2 在 §4 登记）；`/prompt` 打印结构含头部与尾部标签名。
  9. `/stats` 输出包含：活跃窗口 token 数、`active_cursor_id`、`memories` 条数三项。
  10. CLI 对空输入、Ctrl-C、EOF 正常退出且不产生半条日志行（末行 JSON 可解析）。
- **停手上报条件**：`handle_turn` 契约需变更（触碰 `AGENTS.md` §4.1 红线）。

### Stage 2.5 — 主对话协议可切（D15 / D16）
- **性质**：用户在 S5 完成后提出的架构变更，插入在 S6 之前
- **白名单**：`config.example.yaml`、`app/config.py`、`app/llm.py`、`app/cli_chat.py`、`tests/test_config.py`、`tests/test_llm.py`、`tests/test_core.py`
- **验收断言**
  1. `config.example.yaml` 叶子从 39 → **41**（新增 `models.main_chat_protocol: google`、`models.disable_thinking_kwargs: true`）；`tests/test_config.py` 的 39 口径同步改为 41，`test_all_template_values` 补两项断言。
  2. `app/config.py`：`ModelsCfg` 新增 `main_chat_protocol: str`（`∈ {"google", "openai"}`，其它 → `ConfigError`）与 `disable_thinking_kwargs: bool`（必须是 `bool`，字符串 `"true"` → `ConfigError`）；**交叉校验**：`main_chat_protocol == "openai"` 且 `endpoints.gemini == ""` → `ConfigError`。
  3. `app/llm.py`：`OpenAICompatClient.__init__` 新增 `disable_thinking_kwargs: bool = True`；`False` 时 `create()` 调用**不含** `reasoning_effort` 与 `extra_body`（用假 SDK 捕获 kwargs 断言键不存在）；`True` 时行为与 S1.5 断言 2 一致。
  4. `app/cli_chat.py` `build_core`：`main_chat_protocol == "google"` → `GeminiClient`；`== "openai"` → `OpenAICompatClient(api_key=api_keys.gemini, model=main_chat, base_url=endpoints.gemini, provider="gemini", disable_thinking_kwargs=cfg.models.disable_thinking_kwargs)`；提纯客户端同样传 `disable_thinking_kwargs`。
  5. `tests/test_core.py` 新增：protocol=openai 时 `isinstance(core.client, OpenAICompatClient)`；protocol=google 时 `isinstance(core.client, GeminiClient)`。
  6. `config.yaml`（用户本地）同步加两个字段并加中文注释说明开关用法。
- **停手上报条件**：需要改 `api_keys.gemini` 等字段名（D15 明确 v0.1 不做）。

### Stage 6 — 端到端实测（`@pytest.mark.integration`，默认跳过）
- **性质**：**非 L3 施工任务**，由 L2 在 S0~S5 全绿后向 L1 汇报，由用户与 L1 决定是否执行（涉及真实 API Key、真实模型下载、真实 `memory/` 写入）。
- **前置**：`config.yaml` 就位（真实 Key）、`memory/SOUL.md` 与 `memory/USER.md` 由用户手写。
- **验收口径（人工 + 日志）**
  1. `config.yaml` 临时设 `1500 / 600`，用 `.venv/Scripts/python.exe app/cli_chat.py` 连续对话 8~12 轮，`/stats` 显示换页已触发、游标已推进。
  2. `/evict` 单步触发一次，`/search <关键词>` 能召回刚归档的原子事实，相似度分数与预期相符。
  3. `/prompt` 打印的 `system_instruction` 头部与前一轮**逐字节相同**，动态内容全部位于尾部。
  4. 实测记录：各模型真实可用 model id、Prompt Cache 命中率、`tiktoken` 估算与 Gemini 真实 token 的偏差百分比（**记录进本 PLAN 的「实测回填」小节，不作为 v0.1 阻断项**）。
  5. `memory/` 与 `data/` 未被任何单测触碰（`git status` / 文件 mtime 核对）。

---

## 3. 里程碑勾选（L2 收尾时勾选）

- [x] S0 骨架、配置与隔离基线
- [x] S1 原始日志与 SQLite 存储
- [x] S1.5 LLM 客户端协议与 Fake 注入
- [x] S2 Embedding 与三层漏斗检索
- [x] S3 XML 语义边界与缓存锁死拼装
- [x] S4 35k/15k 换页与提纯入库
- [x] S5 `handle_turn` 与终端外壳
- [x] S2.5 主对话协议可切（D15/D16，S5 后插入）
- [x] S5.5 `/history` 历史浏览命令（S5 后插入）
- [x] S5.18 消息合并（动态防抖 + 乐观执行/抢占）—— **已完成**（S5.18a `7d197c6` + S5.18b `a39517a`），设计见 §6
- [x] S5.19 输入行接管（msvcrt）修复打字中途回复顶空行/吞名称
- [x] S5.20 输入侧接管改默认关闭 + 输出侧原子写下沉回退路径
- [x] S5.20.1 输入中回复到达时的清行时序修复（`reading_input` / `interrupted_input` 两标志；3 条竞态回归）—— **已完成** `1b35bc4`（410 tests green，2 轮）
- [x] S5.21 输出拆条兜底（`\n{2,}` → `|||` + `.strip()` + 去空，v0.1 收尾补丁）
- [x] S5.22 归档备份与 `/evict` 强制执行（先备份 → 移出活跃窗口 → 提纯入库；`window.archive_backups` 默认 5，v0.1 收尾补丁）—— **已完成** `a59dfac`（353 tests green），首次走 worktree 沙箱施工
- [x] S5.23 归档配对档案（原料 + 提纯原始响应 + 入库事实同文件落盘，便于调提纯 prompt；`fast_worker_a` 默认 GLM-5.4，M4 需探活 ALIVE）—— **已完成** `829669f`（365 tests green）
- [x] S5.24 噪音门误伤中文短词修复（“火星”“面馆”“git”被 `len<=4` 直接跳过检索；改为只拦纯语气词），沙箱 `wip/S5.24` 施工 —— **已完成** `2a920cd`（407 tests green）
- [x] S6 端到端实测（integration，非 L3）—— **已完成（2026-12-08 用户真机实测，GLM-5.4 + Qwen3-Embedding-0.6B）**：evict 强制 / 自动换页（含积压兑底）/ 配对档案 / raw_logs 不删行 / 提纯质量（v4 prompt）/ `/search` 召回 / `sim_threshold` 校准 / `/prompt` 头部锁死 / 去重 update 全部通过；实测记录见 §4「S6 实测回填」
- [x] **S5.25（v0.1.5）QQ 网关薄适配器**（新建 `app/adapters/qq_gateway.py` + `app/qq_bot.py`；经 `TurnCoordinator` 投递；管理员只读斜杠命令；本机 LLBot 全链路联调）—— **已完成 `d10adb7`（498 tests green）+ 本机联调通过（2026-12-08 21:46，用户小号 3559448155 登录 LLBot，大号 2317407549 发 /stats、4 轮聊天、1 张图片全部走通）** —— **已完成（沙箱 commit `0dfd5af`，498 tests green）**；本机联调待用户 + L1 执行
- [x] S5.25b（v0.1.5 补丁）QQ 侧开放全部管理员命令（`/evict` 透传 `force=True` 复用 `format_evict`；`/exit` `/quit` 发「QQ 网关已停止」后独立线程延迟 0.5s `stop()`；删除「QQ 侧不支持该命令」；`/reset` `/stop` 不造、落「未知命令」）—— **已完成（沙箱 `9dafc2f`，506 tests green）**，主仓库已 apply，3 轮 506 green
- [ ] S5.26（v0.1.5）Windows 服务器**实机**部署（脚本已入库 `e397f73`：`deploy/windows/{install,memory_backup,uninstall}.ps1` + `deploy/README.md`；服务器上按清单执行 + 管理员 QQ 发 `/stats` 验收）—— **S5.25 本机联调通过后**由用户执行
- [ ] S7a（v0.2）KV Cache 保序校验（取消 SOUL/USER xml_escape）+ `<recent_sessions>` 近况摘要（退出时触发）
- [ ] S8（v0.2）双通道原子化向量库（`events` + 豁免衰减 `glossary`；**锚点路由保留**）
- [ ] S9（v0.3）睡眠状态机网关（全局单例锁 + `set_presence` + 防抖层 `pending_inbox` 阻塞 + QQ 侧接入）
- [ ] S7b（v0.3，S9 之后）睡眠节律日结归档 + `<mood_momentum>` 情绪残余 + 日内高水位安全阀
- [ ] S10（v0.4）真实世界信号流接入（本地状态暗线 + 真实 RSS/独立音乐源）

---

## 4. 返工记录 / 第三层实现优于任务单 / 实测回填

| Stage | 类型 | 内容 |
| :--- | :--- | :--- |
| S1 | 返工 1 轮 | L3 自加 `_append_lock`（`msvcrt.locking` 锁 `1<<62` 偏移）超出任务单且在 FAT32/网络盘会直接失败，按 D2「不缓存跨实例」口径删除；`mark_accessed` 的 `accessed_at or clock()` 吞掉合法时间戳 0，改 `is None` 判断 |
| S1.5 | 返工 1 轮（任务单事实错） | 任务单写的 Gemini `contents` 扁平 `{role, text}` 会被真实 SDK 拒绝（`Content.text: Extra inputs are not permitted`），改为 `gt.Content(role, parts=[gt.Part(text)])`，L3 停手正确 |
| S2 | **PLAN 断言 2 笔误** | 原文「长度 4 → 触发检索；长度 5 → 不检索」与 `ARCHITECTURE.md` §5.1「`<= 4` 跳过」相反（同句括号已写「严格按 `<= 4` 判定」）。**按 ARCHITECTURE 执行**：长度 4 不检索、长度 5 检索；测试按此口径 |
| S2 | 任务单口径澄清 | 回溯锚点命中时：有效门槛**替换**为 `recall_anchor_sim_threshold`，候选走同一双通道排序，仅名额扩至 `recall_anchor_top_k`，不做二次补位 |
| S3 | **依赖补齐（L2 自行批准）** | `requirements.txt` 新增 `tzdata>=2024.1`：D11 要求 `<turn_context>` 按 `config.timezone` 本地时区展示，stdlib `zoneinfo` 在 Windows 上无此包会抛 `ZoneInfoNotFoundError`（已实测）。纯数据包、零网络、零副作用，不属架构变更 |
| S3 | 返工 1 轮（任务单口径） | 模板 `<soul>\n{…}\n</soul>` 两侧换行与「`.text == 原文`」断言冲突；裁决：模板字节保持，断言改为 `.text == "\n" + 原文 + "\n"`（不用 strip），另加模板字节全等断言 |
| S4 | 返工 1 轮（算法加约束 + 任务单 2 处事实错） | ① 软对齐缓冲带内先过滤「切出后剩余 < hard_limit」的候选再评分，带内无达标候选时退化为切出量最大者（防换页后立即重触发）；② 任务单 `cfg.window.__dict__` 在 `slots=True` 下不存在，改显式传参；③ 去重覆盖 SQL 同时刷新 `last_accessed`（PLAN 断言 8 要求，S1 `update_fact` 未覆盖） |
| S5 | **PLAN 断言 8 笔误** | 原文把 `/evict` 列入「零 LLM」斜杠命令，但 ARCHITECTURE §8 定义 `/evict` = 「手动强制触发一次切块归档，单步验证断点算法与 GLM 提纯质量」，**本就要调提纯模型**。裁决：`/evict` 只要求主链路零调用，未超阈值时提纯也零调用 |
| S5 | 任务单 5 处口径澄清 | ① `\|\|\|` 拆条：3+ 连续 `\|` 视为一个分隔符（`re.split(r"\|{3,}")`），否则 `"a\|\|\|\|\|b"` 会得到 `["a","\|\|b"]`；② `build_core` 增加 `embedder=` 注入点，装配测试不加载 FastEmbed（`Retriever.__init__` 会立即编码锚点）；③ 换页挂载测试需预置 2 轮完整对话才有 `assistant→user` 断点；④ `/prompt` 的「只读」= 不写 `raw_logs.jsonl`，检索命中刷新 `access_count` 是 S2 既定副作用；⑤ REPL 测试 `input_fn=lambda _: next(lines)`，`StopIteration` 与 `EOFError` 同处理 |
| S5.5 | 用户增量需求 | 新增 `/history [n]`：从 `raw_logs.jsonl` 读最近 n 条（默认 20，上限 500）并以本地时间打印，**零 LLM、只读、不写文件**。解决终端窗口关闭后滚屏丢失、翻不到历史的问题 |
| S5.6～S5.17 | 用户实测反馈的 6 个修复 | ① S5.6 静默 httpx 日志；② **S5.12 修 S5.11 的失效修复**——openai SDK 是首次 `chat()` 才延迟 import，`httpx2` logger 在配置日志时尚未创建，遍历 `loggerDict` 无效，改为在 handler 上挂 `logging.Filter`（按 `record.name` 前缀丢弃）；③ S5.11/S5.16 输出前清行 + 重画提示符，消除输出与输入行互相覆盖；④ S5.13 空回车与 worker 忙碌时不再刷 `你：`；⑤ S5.9/S5.10 启动回放改为无感问答流（无横幅/编号/时间戳），名字从 `SOUL.md` 的 `<name>` 读；⑥ S5.14/S5.15 实时输出加说话人名字 + 用户名从 `USER.md` 的 `<name>` 读；⑦ S5.17 按**物理行**加前缀（修气泡内换行导致续行没名字） |
| **S5.18** | **已完成（S5.18a + S5.18b）** | **上一轮（推迟期）4 次 L3 停手史实**：均为**任务单规格冲突**（L3 判断全部正确）：① 即时落盘 vs 旧测试的交错日志断言；② `on_user_message` 回调线程归属；③ 零窗口语义（合批/抢占是否仍生效）；④ `google-genai` 迭代器 `close()` 不关底层流。**已验证事实**：openai（httpx2）的 `stream.close()` **确实**关闭底层响应流（MockTransport 实测 `closed=True`）；`google-genai 3.7.0` 的 `generate_content_stream()` 迭代器 `close()` **不**关闭底层响应流（`HttpOptions.httpx_client` 可注入，可做 recording transport 包装实现真中断）。用户决定：**不做真打断**，合并功能换窗口做。**本轮施工（`L1-20261207-223200-S5.18`）已完成**：S5.18a `7d197c6`（四阶段核心方法 + `retrieval.mark_accessed` 开关，零行为变更）→ S5.18b `a39517a`（`app/session.py` `TurnCoordinator` 动态防抖 + 单 worker 批处理 + 提交前抢占 + 独立日志锁；`app/cli_chat.py` 改走协调层；`tests/test_session.py` 新增 16 项离线测试；`tests/test_core.py` 队列辅助换事件同步 + 新增顺序提交每条独立成轮回归）。**本轮 3 次停手与 L2 裁决要点**：① `barrier` 超时 vs 完成保证 → 成立，裁决 `barrier()` 与 `close()` 一致用**无限等待**；② 零窗口 legacy 下 `ContextBuilder` history 含后续已落盘消息 → 成立，但 PLAN §6.3 要求「ContextBuilder 行为不变」且 `core.py`/`context_builder.py` 不在白名单，本轮**不处理**（见下方已知限制 1）；③ 四阶段下 `/prompt` 不更新 `_last_prompt` → 属 S5.18a 遗留，`core.py` 不在白名单，记入已知限制 2。**第 3 轮停手（`msg_id` 竞态）**：`RawLog.append` 为「读 max → 写 max+1」无同步，前端 `ingest_user` 与 worker `commit` 并发会产生重复 `msg_id`；L2 裁决**不改 `rawlog.py`（S1 契约）**，改在 `TurnCoordinator` 内新增**独立**日志锁 `_log_lock` 包住 `ingest_user`/`commit`，与状态锁 `_lock` **绝不嵌套**（不违反「持状态锁不得调 `core.*`」），`_log_lock` 内不调任何 `on_*` 回调。最终验收：**241 passed / 0 failed，`py_compile` 退出码 0（连续多轮）**；`handle_turn` / `app/llm.py` / `chat()` 签名一字未改，未新增 `/reset` `/stop` |

（以下由 L2 追加）

**S5.18 已知限制（本轮按裁决不处理，留待后续 Stage / v0.2）**：

1. **零窗口 legacy 模式下 `ContextBuilder` 仍读整个活跃日志**，因此排队的后续消息会提前进入 history。真实运行 `base_window=2.0` 不受影响（合批后一次性 `prepare`）；本轮按 PLAN §6.3「ContextBuilder 行为不变」不处理，需改 `core.py` / `context_builder.py` 时由 L1 另开 Stage。
2. **四阶段下 `commit()` 不更新 `_last_prompt`**，`/prompt` 预览会退回空输入（`handle_turn` 旧路径仍正常）。属 S5.18a 遗留，`core.py` 本阶段不在白名单，未修。

**S5.19 输入行接管（`L1-20261207-233500-S5.19`）—— L2 返工/裁决记录**：

- **可行性**：L2 施工前用 `WriteConsoleInputW` 合成 UTF-16 `INPUT_RECORD`（即 Windows Terminal 下 conhost 把 IME 上屏字符投给子进程的路径）实测 `msvcrt.getwch()`：BMP 中文每字 1 次返回、代理对拆成两个 UTF-16 单元、`ENABLE_VIRTUAL_TERMINAL_INPUT` 开关无影响、2000 键突发 0 丢失、方向键以 `\x00`/`\xe0` 前缀到达且不吞后续字符、FOCUS_EVENT 被 `kbhit()` 跳过。**结论：候选框由 IME/WT 自绘、不走子进程 stdin，方案 B 可行**。
- **实现**（仅 `app/cli_chat.py` + 新建 `tests/test_cli_input.py`，`tests/test_core.py` 零改动）：`_RawLineEditor` 持有行缓冲；`on_reply`/`on_error`/斜杠命令输出改为**单次 `write_fn` 原子块** = `_clear_input_line(屏幕上实际显示的前缀 + 缓冲)`（按终端列宽与 `east_asian_width` 估算视觉行数，先清光标行再逐行上移清）+ 块文本 + 重画；用户提交由 `on_user_message` 回调（在 `submit()` 内同步触发）写「清行 + `名字：内容\n`」整块，**主线程回车不再单独写换行**，从根上消灭空行；提示符可见性只在三处改变（新一轮等待输入 / 提交时置 False / 任何输出块写出时置 True——因 `on_reply` 先于 `_finish_batch`，不能按 `is_busy()` 判定）；`_should_take_over` 四条件（`_interactive` ∧ `stdin.isatty()` ∧ `msvcrt` 可导入 ∧ `input_fn is input`）任一不满足即回退到现有 `input()` 路径，旧注入调用零修改可用。
- **L3 停手 5 次，判断全部正确，问题都在任务单**（教训：拆单时把「回退路径的 `input()` 语义」与「接管路径的自绘语义」混写）：① 「先写 `\n` 再清上一行」光标已下移清不到 → 改为提交块自己换行；② 「忙碌不画提示符」与「回复块尾要有 `你：`」冲突 → 输出块无条件重画；③ 块边界 `\n` 规则套到多行回复上 → 只断言无 `\n\n`；④ 接管条件漏了「注入了自定义 `input_fn`」；⑤ CLEAR 顺序写反、折行宽度把未显示的提示符算进去、`你：` 是 4 列不是 3 列。另：第 3 轮 L3 读了 L1/L2 规程后**误把自己当 L1** 去接管流水线（零改动退出），任务单 v4 起在顶部加「层级自判」段并禁止 L3 读 `~/.pi/agent/rules/`。
- **验收**：**289 passed / 0 failed（241 旧 + 48 新），`py_compile` 退出码 0，连续 2 轮**。新增用例覆盖：多行回复单次原子写、已输入缓冲在回复后原样保留与续写提交、无多余空行（提交/回复两种时序）、前缀完整、提交竞态、非 TTY / 无 `msvcrt` / 自定义 `input_fn` 三种回退、Backspace 删码点（含 emoji）、Ctrl-C/Ctrl-Z/Ctrl-D/`/exit` 排空在途轮次、方向键与 Tab/ESC 忽略、轮询不忙等、空回车不刷提示符、斜杠命令先 `barrier`、控制台模式恢复、折行输入整块清干净（2/4 行、中文、提示符可见对照）。

**S5.19 已知限制**：

1. 接管模式**未实现历史 recalls / 光标左右移动**（方向键被忽略），本阶段按任务单只做「行缓冲 + 原子重画」。
2. 视觉行数是按 `east_asian_width` 的**估算**，与 Windows Terminal 对个别字符（emoji 宽度、连字）的实际渲染可能差 1 列；极端情况下折行清行可能残留 1 行，不影响正确性（下一次输出会再清）。
3. **真实 IME 下的最终手感需用户实测**：L2 只能合成 `INPUT_RECORD` 验证字符通道，无法代替真人在 WT + 微软拼音下的候选框行为。

**S5.20 输入侧接管改默认关闭 + 输出侧原子写下沉回退路径（`L1-20261208-133500-S5.20`）—— L2 返工/裁决记录**：

- **实测回填（S5.19 被用户真机否决）**：S5.19 `e44cc64` 在 WT + 中文输入法下，打字能回显、字符通道通，但**按回车后消息不落盘、AI 不回复**（进程 3 分 44 秒零落盘、CPU 增量 0s = 空等）。结论：**真实 IME 组合态下回车被 IME 吃掉当「上屏」，不产生 `\r` 键事件**，`_RawLineEditor.read_line()` 永远收不到提交；合成 `INPUT_RECORD` 验证不了这一层。S5.19 已知限制 3 由「待实测」升级为「实测不可用」。
- **裁决（L1 定）**：可用性优先 → 接管改为**默认关闭**，仅 `COMPANION_RAW_INPUT=1` 显式开启；S5.19 的输出侧修复（单次原子写 + 视觉行清行 + 无空行）**下沉到 `input()` 回退路径**，不让它随输入侧回退一起丢掉。
- **实现**（仅 `app/cli_chat.py` + `tests/test_cli_input.py` + `tests/test_core.py` 两条授权旧测试；`session.py`/`core.py`/`llm.py`/`handle_turn` 零改动，零新依赖）：`_should_take_over` 首条件短路判 `os.environ.get("COMPANION_RAW_INPUT") != "1"`；`run_repl` 回退路径新增闭包 `write_block`，**同一块、两种投递**——交互模式每块恰一次 `sys.stdout.write`（清行 + 整块 + `\n`），不调 `output_fn`；非交互模式不碰 stdout，assistant/错误逐物理行 `output_fn`，斜杠命令整块一次（S5.18 既有）。提交块清行 = `_UP_CLEAR_LINE + _clear_input_line(上一条可见提示符 + 输入)`（`input()` 回车后光标已在回显行**下方**，须先上移再按视觉行数清，与 S5.16 `echo_user_line` 行为一致）。接管路径（`_RawLineEditor`）一个字符未改。
- **L3 停手 4 次，判断全部正确，问题全在任务单**（S5.19 教训重现）：① v1 与三条旧测试硬编码交付方式冲突（`captured == ""`、`out.count`、`/stats` 单次回调）→ L2 授权改两条 + 纠正一条任务单事实错；② v2 发现 `_clear_input_line` 的「光标在最后一行」假设对 `input()` 回车后不成立（真问题）→ 提交块加 `_UP_CLEAR_LINE`；③ v3 L2 再次把「接管模式块尾带 `PROMPT`」的语义混写进回退路径（`on_reply` 触发时提示符恒不可见）→ 回复块尾无 `PROMPT`；④ 中转站 `relay-codex` 两次 5xx 过载（非停手），按「容灾 ≠ 不稳定兜底」在原通道间隔重试通过，未动订阅。
- **验收**：**331 passed / 0 failed（289 旧 + 42 新），`py_compile` 退出码 0，连续 2 轮**。L2 另用独立探针（`builtins.input` 真身 + 真 TTY + msvcrt 可用 + 无环境变量）确认默认启动走 `input()` → `raw_log` 落盘 user/assistant 两行 → `set_mode` 零调用 → 提交块与回复块各一次原子写、无空行；环境变量 `"0"`/`"true"`/`""`/未设置均不启用接管。新增用例：默认路径提交落盘、多行回复单次原子写、提交块清回显无空行、折行回显按视觉行清（1/2 行）、斜杠命令单块无前缀、多行错误两种投递、五条件门控（env × 原 4 维度）。
- **待用户真机复测**：默认 `启动聊天.bat`（无环境变量）能否正常提交/落盘/回复；确认后可再试 `set COMPANION_RAW_INPUT=1` 验证接管路径在真实 IME 下的回车行为（若仍不提交，则接管模式需改走 `ENABLE_VIRTUAL_TERMINAL_INPUT` / `ReadConsoleInputW` 方案，另开 Stage）。

**S5.20.1 输入中回复到达时的清行时序修复（2026-12-08 补丁，L1 直办验收）**

- **来源**：工作区遗留的未提交改动（无 RunTag、无任务单，判断为上一轮会话半成品），L1 核实后验收合并。
- **修的 bug**：S5.20 下沉到 `input()` 回退路径的「输出侧原子写」在「用户正在打字、AI 回复到达、然后用户才按回车」的时序下，提交块清行算错——① 回显已被回复块清掉，提交块仍 `_UP_CLEAR_LINE` 上移 → 留一行空白；② 折行长消息按折行数上移 N 行 → **吃掉 AI 回复的最后一行**。
- **实现**：仅 `app/cli_chat.py::run_repl`（+15 行）：新增 `reading_input` / `interrupted_input` 两标志，`input_fn()` 前后置位，`write_block` 据此选清行序列（被打断后的提交只清当前行）。`session.py` / `core.py` / 接管路径（`_RawLineEditor`）一字未动。
- **测试**：`tests/test_cli_input.py` 新增 3 条（+108 行），用 `_BlockingFirstChat` 精确控制回复时机复现竞态，断言控制序列本身：前两条在旧代码上**确认失败**（stash 源码验证），第三条为「回复前就按回车」的回归守卫（新旧均过，正确）。
- **验收**：**410 passed / 0 failed（407 旧 + 3 新），`py_compile` 退出码 0，连续 2 轮**。
- **已知限制**：真实 IME 下的最终手感仍需用户真机确认（与 S5.20 同）。

**S5.21 输出拆条兜底（`L1-20261208-143600-S5.21`）—— L2 施工记录**：

- **范围**：仅 `app/core.py::split_bubbles`（+1 行）与 `tests/test_core.py::test_split_bubbles_rules`（`cases` 字典 +7 条）。在 `re.split(r"\|{3,}", ...)` 之前先 `re.sub(r"\n{2,}", "|||", text)` 把连续空行归一为分隔符；单换行 `\n` 不参与归一，段内列表/科普排版原样保留。`re.split` 模式、`.strip()`、过滤空片段推导式、函数签名全部未动；`handle_turn` 一个字节未改，D12 守住（`assistant` 行仍逐字节落盘模型原文，拆条只作用于返回值）。
- **L3 施工**：`relay-codex/gpt-6.2-sol --thinking medium`，一次通过，零停手、零返工。派发前探活 `relay-codex` 两次 `UNSTABLE`（45s 超时），按「容灾 ≠ 不稳定兜底」间隔 40s/50s 原通道重试，第 3 次 `ALIVE`，未动订阅。L3 运行期中转站 3 次 5xx 由 SDK `auto_retry` 自愈。
- **验收**：**331 passed / 0 failed，`py_compile` 退出码 0，`<verify_cmd>` 原文连续 2 轮全绿**（只扩展 `cases`，测试函数数不变）。新增 7 条用例覆盖 5 项断言（`\n|||`、`\n\n` 漏切、`\n\n\n`、段内单换行保留、纯空白片段过滤 ×2）+ 1 条单换行回归守卫（`"a\nb\n\nc"` → `["a\nb", "c"]`）；原 7 条用例含 `"a|||||b"` → `["a","b"]` 原样保留。L2 另跑两组独立探针：① 12 项断言全过；② **退化守卫**——对不含 `\n{2,}` 的 20000 次随机输入，新旧实现输出逐字节一致 0 差异，证明补丁对既有 `|||` 路径零副作用；③ D12 端到端探针 3 组含连续空行回复：`raw_logs.jsonl` 落盘逐字节等于原文、返回值为拆条后、回放路径 `split_bubbles(raw)` 与实时返回值一致。
- **已知限制**：① 本轮按规约只处理 `\n{2,}`，**不处理 `\r\n`**（SDK 返回文本已是 `\n`；若后续接入的通道返回 CRLF，需另开 Stage 加 `\r?\n{2,}`）；② `\n{2,}` 归一与 `|||` 同时存在时两条路径叠加生效，属预期；③ `app/cli_chat.py` 回放（`:194`）与 `on_reply`（`:482`）复用同一 `split_bubbles`，自动获得本补丁，未改动。

**S5.22 归档备份与 `/evict` 强制执行（`L1-20261208-152500-S5.22b`）—— L2 施工记录（首次沙箱施工）**：

- **范围**：白名单 8 文件全部命中、零越界。`app/memory_pager.py`：`evict(*, force=False)`，`force=True` 跳过 `should_evict()` 门槛；新增 `_write_backup` / `_prune_backups`，`EvictResult` 新增 `backup_path: str | None`（无默认值，所有构造点显式传）。`app/core.py` 只动 `CompanionCore.evict` 方法（透传 `force`），**`handle_turn` 方法与模块级函数一个字节未改**（Diff 中零出现）。`app/cli_chat.py` 只动 `/evict` 一行（`force=True`）+ `format_evict`。`app/config.py` 仅 `WindowCfg` 加 `archive_backups: int`，强校验复用既有「`window.*` 最小 1」口径，未写专门分支。`config.example.yaml`：`models.embedding → intfloat/multilingual-e5-large`（R7 消解）+ `window.archive_backups: 5`。叶子 41 → 42。
- **归档三步顺序**：① `_write_backup`（`open("x")` 独占创建 + `fsync`；失败 → `PagerError` 且 `unlink` 本次创建的文件，不留半写）→ ② `_prune_backups` → ③ `_purify` → 事务（入库 + 游标推进同事务，D6 不变）。备份**先于**提纯调用，探针以 `client.calls == 0` 证明。提纯失败时备份**保留**并在结果中报告路径。
- **自动路径与手动路径分离**：`handle_turn`（`core.py:71`）与 `session.py:179` 调 `pager.evict()` 无参 → 默认 `force=False`，**两文件零改动**；测试分开写（`test_force_evict_below_threshold` 用 `monkeypatch should_evict → pytest.fail` 证明 `force` 真的跳过门槛；`test_automatic_evict_keeps_threshold` / `test_handle_turn_does_not_force_evict_below_threshold` 证明门槛仍在）。
- **L3 施工 3 轮，零停手**（`relay-codex/gpt-6.2-sol`，high → medium → high）：第 1 轮一次通过 351 tests；第 2 轮是 L2 裁决的微调（提纯失败时把备份路径告诉用户，而非隐藏）；第 3 轮修 L2 探针发现的**真实场景缺陷**——`build_core` 用 `time.time()` 秒级时钟，同一秒内第二次 evict 必撞 `open("x")` → `FileExistsError` → 整个 evict 中止（自动换页后紧跟 `/evict`、或 v0.3 QQ 网关连发命令时必现）。裁决：冲突时**追加 `-n` 后缀**（`raw_logs.<ts>-1.jsonl`…上限 1000）而非中止，排序键改 `(ts, n)`。修复后同秒连发 4 次全部 `ok`。另：第 2 轮首派遇中转站 `Our servers are currently overloaded`（SDK auto_retry 3 次均败 → 空响应退出），按「容灾 ≠ 不稳定兜底」在原通道间隔 45s 重试通过，**未动订阅**。
- **授权改写 1 条旧测试**：`test_slash_commands_never_call_model` 的 `"below_threshold" in output[1]` → `"evict: no_boundary"`（该用例 `make_core()` 无任何消息，强制跳过门槛后 `find_boundary([])` 返回 `None`；L2 派发前核实事实后定死唯一改法，不让 L3 二选一）。其余 5 条断言一字未动。
- **验收**：**353 passed / 0 failed（331 旧 + 22 新），`py_compile` 退出码 0，沙箱内连续 2 轮 + 主仓库 `git apply` 后再 1 轮全绿**。新增 22 条用例覆盖 PLAN §8 全部 6 条断言：备份**字节级**等价（比要求的「逐行 JSON」更强）、备份失败注入在 `os.fsync` 并断言 `__cause__` 是 `OSError`、滚动保留用**非单调时间戳** `(100, 1, 20, 9, 10)` 验证「按数值排序」、同秒三份排序 `T-2 > T-1 > T`、文件名溢出精确断言 1001 次尝试序列、`archive_backups` 缺失/`0`/`-1`/`"5"`/`5.0`/`True` 六种非法值各自报对应消息。L2 独立探针（真实时钟 + `build_core` 全链路，`tmp_path` 内）：自动路径 3 轮后 `cursor=0`、`raw_logs.jsonl` 6 行字节不变、同秒 4 连发 0.11s 全部成功、默认保留 5 份写 7 剩 5。
- **沙箱流程（项目 AGENTS §6 首次实跑）**：`git worktree add .worktrees/<RunTag> -b wip/S5.22b` → 沙箱 commit `41cbe1e` → `git diff c80c6b4..HEAD -- <8 白名单>` 生成 571 行补丁 → 主仓库 `git apply --check` 通过 → `git apply` → 主仓库 verify 全绿 → `git add <8 文件>` → `a59dfac`。主仓库 git 历史未动；施工期间主仓库 `app/` 一个字节未变，用户可正常聊天。
- **已知限制**：① 备份文件名时间戳来自注入的 `clock()`（生产为秒级 `time.time()`），同秒靠 `-n` 后缀区分，**排序以 `(ts, n)` 为准**而非 mtime；② `archive/` 目录内不匹配备份命名的文件（如用户手动放入的笔记）**不会被清理**，属设计意图；③ `_prune_backups` 在提纯之前执行——若提纯失败，被清掉的最旧备份不会恢复（它本就超出了保留份数，不影响正确性）；④ **用户本地 `config.yaml` 需手动补 `window.archive_backups: 5`**（否则 `load_config` 按 S0 契约显式报 `required field missing`，这是强校验的预期行为，不是 bug）；`models.embedding` 用户已自行改为 e5-large，无需再动。

**S5.23 归档配对档案与提纯可追溯（`L1-20261208-160500-S5.23`）—— L2 施工记录（沙箱 `wip/S5.23` → 沙箱 commit `5e70a85` → 主仓库 `829669f`）**：

- **范围**：白名单 3 文件全部命中、零越界（`git diff --name-only` 仅 `app/memory_pager.py`、`tests/test_memory_pager.py`、`tests/test_core.py`）。`handle_turn` 零出现；`app/cli_chat.py`（含 `PURIFY_INSTRUCTION`）、`core.py`、`session.py`、`store.py`、`config.py` 一个字节未动；`EvictResult` 字段与顺序、`format_evict` 输出不变。
- **实现**：① 归档改为 `memory/archive/<ts>[-<n>].json` 单文件配对档案，键序固定 `archived_at / cut_msg_id / evicted_count / model / purify_instruction_sha / messages / purify_raw / facts / purify_error`；`facts` 每项 `{fact, category, importance, stamped, inserted_id, dedup}`（`dedup ∈ {insert, update}`，`inserted_id` 在 update 时为被覆盖的既有 id）。② 写入时序：`_write_backup` 先写占位档案（`_atomic_write_json`：同目录 `<name>.tmp` 独占创建 → `json.dump` + `fsync` → `os.replace`；失败 `finally` 删 `.tmp`，目标文件不出现）→ `_prune_backups(keep_path=本次档案)` → `_purify` → 事务提交 → `_backfill`（读回占位档案、覆盖三字段、再原子写）。③ `_purify` 返回 `(facts, raw_response)`，内部新增 `_last_purify_raw / _last_purify_error` 记最后一次失败尝试；`purify_error` 形如 `"JSONDecodeError: …"`。④ `_purify_instruction_sha` 在 `__init__` 对已注入字符串算 `sha256[:12]`（当前 `cli_chat.PURIFY_INSTRUCTION` 指纹 `9c770c3783e2`）；`model` 取 `client.model` → `client.name` → `"unknown"`。
- **L3 施工 7 次派发，3 次正确停手，零返工**（`relay-codex/gpt-6.2-sol --thinking high`）：① **第 2 次 L3 误把自己当 L1**——读完 `~/.pi/agent/rules/pipeline.md` + `board-wt.md` + skill 后去跑单仓库锁自检、`Get-CimInstance` 查进程、读 sidecar，然后以「已有 L2/L3 在跑」为由零改动退出（判断本身没错，错在越级）。根因：派发提示词只有「严格阅读并执行 .task」，任务单 v1 的「层级自判」段位置不够靠前、且没解释「主仓库根的 `.stage*_run.sh` / `.agent-*` 是 L2 自己的」。v2 起任务单首行加粗写死「你是 L3 不是 L1/L2」+ 明列禁止动作（读 rules/skill、锁自检、探活、开看板、`Get-CimInstance`、读 sidecar/run.log、改 PLAN/commit）+ 说明「任务单在主仓库根、代码在沙箱是设计意图」；派发提示词也加「你是 L3 底层施工队（不是 L1/L2），cd 进沙箱」前缀。② **第 3 次停手：任务单自相矛盾**（§0 禁 `git add`，§5 要求 `git add -N .`）——L3 正确；v3 把 `git add -N` 改为可选。③ **第 4 次停手：真实规格冲突**——保留 N=1、目录已有 `100.json`、时钟回拨生成 `99.json` 时，按 `(ts, n)` 淘汰会在回填前删掉本次占位档案，与「提纯失败时档案保留 / 成功后回填」矛盾。L2 裁决：`_prune_backups(keep_path=)` **本次档案豁免**——取 `(ts, n)` 最新 N 份为保留集，本次档案不在其中则顶掉保留集最旧一份（总数仍 ≤ N），既守上限又保证每次提纯都有档可回填；补 `test_clock_rollback_keeps_current_archive_within_limit`（N=2 / N=1 两参数）。其余 4 次为中转站 `Our servers are currently overloaded`（SDK auto_retry 3 次均败 → 空响应退出），按「容灾 ≠ 不稳定兜底」间隔 45～55s 原通道重试，**未动订阅**。
- **L2 对 L3 超出任务单的守卫的裁决（全部接受）**：① `_atomic_write_json` 用 `.tmp` 独占创建（`open("x")`）+ 发布前二次 `lexists` 复查，替代任务单参考实现的 `open("w")`——防止两个 writer 共用 `.tmp` 互相覆盖；副作用：若目录残留同名 `.tmp`，回填会抛 `PagerError`（L2 探针确认目标档案保持完整、`.tmp` 不被误删），属可接受的保守行为。② `_purify` 的 `except` 合并为单个 `except Exception` 再按类型分流日志文案——两类 `logger.warning` 文案逐字保留，语义等价。③ 新增 `test_backfill_fsync_failure_keeps_placeholder_and_committed_data` 把「回填失败不回滚入库」写进测试（任务单 §4.1 要求）。
- **验收**：**365 passed / 0 failed（353 旧 + 12 新），`py_compile` 退出码 0；沙箱内连续 2 轮 + 主仓库 `git apply` 后 1 轮全绿**。改写 8 条既有备份用例（只改格式相关断言，用例数不减），新增 12 条：配对档案 9 键序 + `messages` 逐条等价 + `sha` 独立重算、2 条 fact 的 `stamped`/`inserted_id`/`dedup` 与库一致、update 分支记既有 id、`purify_raw` **逐字节**等于响应（含前导空白/`\r\n`/缩进）、`purify_instruction` 不同 → sha 不同、占位档案先于 `_purify` 可见、legacy `raw_logs.*.jsonl` 三份原样保留、时钟回拨 N=2/N=1、`client.chat` 抛异常 → `purify_error == "RuntimeError: boom"` 且 `purify_raw is None`、事务回滚后档案仍为占位、`model` 优先 `.model`、`test_core` 端到端用 `cli_chat.PURIFY_INSTRUCTION` 指纹。L2 独立探针（真实 `build_core` 风格、`tmp_path`）：9 键序正确、文件尾 `\n`、无 `.tmp` 残留、sha 与 `hashlib` 独立计算一致。
- **沙箱流程**：`git worktree add .worktrees/<RunTag> -b wip/S5.23` → L3 在沙箱施工 → L2 质检 → 沙箱 commit `5e70a85` → `git diff c6fa6be..HEAD -- <3 白名单>` 生成 763 行补丁 → 主仓库 `git apply --check` 通过 → `git apply` → 主仓库 verify 365 全绿 → `git add <3 文件>` → `829669f`。主仓库 git 历史未动，施工期间主仓库 `app/` 一个字节未变。
- **已知限制**：① S5.22 已生成的 `raw_logs.<ts>.jsonl`（用户目录现有一份 `raw_logs.1796716525.jsonl`）**不迁移、不删除、不纳入淘汰**，它会一直留在 `archive/` 直到用户手动清理；② `purify_raw` 用 `ensure_ascii=False` 落盘，若模型响应含**孤立代理项**（lone surrogate，真实 OpenAI SDK 的 JSON 解码不会产生）会在回填时抛 `UnicodeEncodeError → PagerError`（此前 S5.22 该场景只会静默返回 `purify_failed`），属极端边界，不处理；③ `archived_at` 来自 `clock()`（秒级），同秒多次 evict 靠 `-<n>` 区分，与 S5.22 一致；④ 调 prompt 时用户可直接对比同目录下不同 `purify_instruction_sha` 的档案（换 prompt 一眼可分），本轮按要求**未改 `PURIFY_INSTRUCTION`。

**S5.24 噪音门误伤中文短词修复（`L1-20261208-180500-S5.24`）—— L2 施工记录（沙箱 `wip/S5.24` → 沙箱 commit `a96324b` → 主仓库 `2a920cd`）**

- **范围**：白名单 2 文件全部命中、零越界（`git diff --name-only` 仅 `app/retrieval.py`、`tests/test_retrieval.py`）。`handle_turn` 零出现；`clean_text` / `cosine` / `Hit` / `Retriever.__init__` / `recent_score` / `search()` 其余部分一个字节未动；`config.py` / `config.example.yaml` / `memory_pager.py` / `context_builder.py` / `store.py` / `cli_chat.py` 未动；anchor 路由、双通道排序、去重逻辑原样；`sim_threshold` 本轮未动。
- **实现**：① 新增模块级常量 `_NOISE_TOKENS: frozenset[str]`（49 项：CJK 单字/叠字语气词 + 小写拉丁应答词 `ok okay hmm hehe haha lol omg yeah yep nope…`，**不含** `git` / `hello` / `hi` / `hey` 等有实义或打招呼词）；② 新增纯函数 `_is_noise(text, max_len)`，三条**互斥**路径按 A→B→C 顺序独立返回：A 清洗后为空 → 噪音；B 纯 ASCII → `clean.casefold() in _NOISE_TOKENS`；C 含非 ASCII → `clean in _NOISE_TOKENS`（整词匹配，**不做逐字符子集判定**，`"行好"` 不拦）；③ `search()` 的噪音门那一行替换为 `if _is_noise(query_text, cfg.noise_gate_max_len):`，`max_len` 保留在签名里但**不参与判定**。
- **⚠️ L2 裁决（请 L1 复核）—— PLAN §8 第 1/2 条存在内部张力**：第 2 条写「纯 ASCII 仍按 `len <= noise_gate_max_len` 跳过（如 "ok" "hmm"）」，但验收断言 1 要求 `"git"`（纯 ASCII、长度 3）**必须进检索**——两条在长度规则下不可兼得（`"git"` 与 `"ok"` `"hmm"` 同为 ≤4 字母的 ASCII 短词，长度无法区分「应答词」与「有实义关键词」）。L3 第 1 次派发即正确停手指出此矛盾。**L2 以 5 条验收断言为最高优先级裁决**：ASCII 路径改用集合判定（`"ok"`/`"OK"`/`"hmm"` 折叠后命中集合 → 跳过；`"git"` 不在集合 → 进检索），长度规则退役、`max_len` 仅保留签名兼容。这不构成「英文路径回归」：旧版拦 `"git"` 正是动机段点名的 Bug，`"ok"`/`"hmm"` 的拦截由集合完整保留。**副作用（可接受）**：`"xyz"` `"abc"` 这类无实义的 ≤4 字母 ASCII 串现在也会进检索（多算一次 embedding，不命中阈值即空返），对中文伴侣聊天场景无实害。**建议 L1 下一轮把 §8 第 2 条措辞改为「ASCII 应答词拦截由 `_NOISE_TOKENS` 承担」并考虑把 `noise_gate_max_len` 标记为废弃**。
- **L3 施工 3 次派发，1 次正确停手，零返工**（`relay-codex/gpt-6.2-sol --thinking medium`）：① **第 1 次正确停手**——发现上述 §5.2 路径 B 与 §6.2 断言 1 的 `"git"` 冲突，零改动退出并给出两个选项；L2 裁决后任务单升 v2（§9 记录裁决，明示「这是 L2 最终决定，不要再因 `max_len` 未用于长度比较而停手」）。② **第 2 次为中转站 `overloaded`**（SDK auto_retry 3 次均败 → 空响应退出，零改动），按「容灾 ≠ 不稳定兜底」间隔 40s 原通道重试，**未动订阅**。③ 第 3 次一次成型。**本轮教训**：任务单 v1 把「纯 ASCII 路径」与「含 CJK 路径」的判定语义分开写了，但**没把验收断言里的 `"git"` 带回路径 B 反验**——拆单时每条验收断言都必须在两条路径上各走一遍。
- **验收**：**407 passed / 0 failed（365 旧 + 42 新），`py_compile` 退出码 0；沙箱内连续 2 轮 + 主仓库 `git apply` 后 1 轮全绿**。改写 1 条既有用例 `test_noise_gate_boundary`（`"早啊你好"`/`"早啊你好呀"` 按新语义不再被拦，断言改为进检索；中段噪音样本扩到 11 个含 `"。"` `"👍"` `""` `"早！"` `"哈。"`；末尾 `clean_text` 示例字典原样保留）。新增 42 条（含 parametrize 展开）：`火星/面馆/git/那个项目/火星项目/git rebase` 各自进检索且 `all_memories` 被调用（wrapper 记录而非 fail 的 monkeypatch）；`早/哈哈/嗯嗯/。/👍/""/ok/OK/hmm` 各自跳过且不触 store 不算 embedding；ASCII 路径 `ok/OK/Ok/hmm/hehe` 跳过、`hello world/git/python` 进检索并显式钉死 `_is_noise("ok",4) is True` / `_is_noise("git",4) is False`；`_is_noise` 边界表 24 行（含 `max_len=0/100` 三路径均不受影响）；`行好/好行` 不拦（守住非逐字符子集）；`git/火星/面馆/项目 ∉ _NOISE_TOKENS`。L2 独立探针（22 例含 `Git`/`GIT` 大小写）ALL_OK。
- **沙箱流程**：`git worktree add .worktrees/<RunTag> -b wip/S5.24`（L1 建，基线 `097a458`）→ L3 在沙箱施工 → L2 质检 → 沙箱 commit `a96324b` → `git diff 097a458..HEAD -- <2 白名单>` 生成 182 行补丁 → 主仓库 `git apply --check` 通过 → `git apply` → 主仓库 verify 407 全绿 → `git add <2 文件>` → `2a920cd`。主仓库 git 历史未动，施工期间主仓库 `app/` 一个字节未变。
- **派发基建备注**：`nohup` 环境下直接调 `pi`（`sh` 包装器）会把 `basedir` 解析成 `C:\c\Users\…` 导致 `MODULE_NOT_FOUND`；本轮改为直接调 `"$NODE" "$HOME/.pi/agent/bin/pi-launcher.js" --mode json …` 绕开包装器。L3 看板首开即 `MATCH`（`UNDER_L2` 三分屏），sidecar `L2`/`L3` 两行记账完整。

**S5.25 QQ 网关薄适配器（`L1-20261208-203135-S5.25`）—— L1 验收记录（沙箱 `wip/S5.25` → 沙箱 commit `0dfd5af` → 主仓库 `d10adb7`）**

- **选型与核实（L1 派发前）**：① NapCat 主仓库 **2026-11-12「docs: ending」删光源码**（commits.atom + tree 页确认，Release 页空），`napneko.github.io` 404；文档站 `napneko.pages.dev` 仍在维护（协议字段可用）。② 备选 LLBot（LuckyLillia，Lagrange 后继）v9.0.12 **2026-12-05** 发版，OneBot 11 为独立插件 `@luckylillia-dev/plugin-onebot11@1.2.0`——**源码级核实**（npm tgz 解包）：鉴权 `authorize()` 先读 `Authorization: Bearer` 再读 URL `access_token`，空 token 跳过；自身消息 `post_type="message_sent"`；带 `message_format` 字段；`echo` 非空才回显。③ `websockets 17.4` 本地源码核实（`with connect()` 必需、`additional_headers`、`max_size=None`、`InvalidStatus.response.status_code`）。④ 官方 Bot API 个人开发者不能主动私聊，排除。**用户拍板**：LLBot / `websockets` 显式依赖 / 按字数延迟 / 先本机跑通；服务器部署拆 S5.26。
- **范围**：白名单 8 文件全部命中、零越界（`git diff --stat 02afd8a..HEAD` 恰 8 文件，1289 行）；`session.py` / `core.py` / `cli_chat.py` / `llm.py` / `context_builder.py` / `retrieval.py` / `store.py` / `memory_pager.py` / `rawlog.py` / `.gitignore` **零 diff**；`handle_turn` 零出现。新增 `app/adapters/qq_gateway.py`（418 行）、`app/qq_bot.py`（39 行）、`tests/test_qq_gateway.py`（675 行，23 个测试函数覆盖 PLAN 断言 1～9）；`config.py` +39（`QQCfg` 10 字段，`qq.*` float 走独立 `>=0 + isfinite` 分支不复用 `[0,1]`，`admin_user_ids`/`allow_group_ids` 允许空列表）；模板 42 → **52 叶子**；`requirements.txt` +`websockets>=13,<18`。
- **L2 施工**：`coreloop/glm-5.4 --thinking medium`，**零返工、零停手、零熔断**；3 张单（T1 medium 配置 / T2 high 网关 / T3 medium 入口）各一次通过；T3 首派中转站 `overloaded` + `Connect Timeout`（SDK auto_retry 3 次均败 → 空响应退出零改动），间隔 45s 原通道重试 1 次即过，**未动订阅**。全程 41 分钟，`exit=0`，`phase_done` 已注入，看板 `L2`/`L3` 均 `MATCH`，sidecar 两行记账完整，无残留进程、无残留任务单。
- **L3 两处超额守卫（L2 审接受，L1 复核同意）**：① `_routing_target`——合批期间若新消息来自**另一个目标**（私聊 A → 群 B），先 `barrier()` 排空再切，防一轮回复发错地方；② `_event_lock`——`stop()` 时让已通过 stopped 检查的 handler 完成 submit 再关 ws。两者均有测试（`test_message_queued_during_reply_keeps_its_destination`）。
- **L1 验收**：主仓库 `git apply --check` 通过 → apply → **`<verify_cmd>` 连续 3 轮 498 passed / 0 failed（410 旧 + 88 新），`py_compile` 退出码 0**。L1 独立探针 3 组：**A** 真实 `websockets.sync` 本机回环——与 `default_ws_factory` 同款 `with connect(url, additional_headers={"Authorization": "Bearer …"}, max_size=None)` 调用，服务端收到 `authorization: Bearer probe-token`（**注意 websockets 把头名小写化**，首次探针断言大写失败属探针 bug），`echo` 回显往返正确；**B** `ws://127.0.0.1:1`（ECONNREFUSED）→ `run()` 退避序列恰 `[1.0, 2.0, 4.0]`，`_stopped=True` 后 `run()` 返回 0；**C** 用户真实 `config.yaml`（无 `qq:` 组）下 `python app/qq_bot.py` 与 `python -m app.qq_bot` 均输出「启动失败：qq: required field missing」返回 1（强校验预期，**非 bug**）。
- **⚠️ 用户须知**：`config.yaml` **必须补 `qq:` 组**（10 字段，见 `config.example.yaml` 末尾或 `.tmp/qq_config_snippet.yaml`）——否则 **`cli_chat.py` 也起不来**（`load_config` 强校验整份配置）。
- **沙箱流程**：`git worktree add .worktrees/<RunTag> -b wip/S5.25`（L1，基线 `02afd8a`）→ L3 在沙箱施工 → L2 质检 → 沙箱 commit `0dfd5af` → `git diff 02afd8a..HEAD -- <8 白名单>` 生成 1437 行补丁 → 主仓库 `git apply --check` 通过 → L1 `git apply` → verify 498 全绿 → `git add <8 文件>` → `d10adb7` → `worktree remove` + `branch -D`。施工期间主仓库 `app/` 一个字节未变，用户可正常聊天。
- **S5.26 部分前置已落地（L1 轨道 A，`e397f73`）**：`deploy/windows/install.ps1`（计划任务 `CompanionQQBot`：开机自启 + 崩溃 1 分钟重启 + 工作目录仓库根 + stdout 追加 `data\qq_bot.out.log`）、`deploy/windows/memory_backup.ps1`（`-Init` 建 `memory/` 独立 Git + 每小时任务 `CompanionMemoryBackup`；无改动跳过）、`deploy/windows/uninstall.ps1`、`deploy/README.md`。PS 5.1 `Parser.ParseFile` 三文件零错；git 逻辑在 `.tmp` 临时副本验证（无 `-Init` 正确拒绝 / init+首提 / 清洁跳过）。**LLBot Desktop v9.0.12 已下载到 `.tmp/llbot/`**（25.6 MB，SHA256 `b2bec89c…91b9`，用户自行解压运行，L1 不替用户跑安装包）。
- **已知限制 / 待联调验证**：① `message_format:"string"`（CQ 码）场景 v0.1.5 **不解析**，原样当文本——用户需在 LLBot 侧保持默认 `array`；② 图片只做下载落盘（D10），不做模态识别，URL 过期（约 2h）则该段丢弃不阻塞回复；③ `admin_user_ids=[]` 时**任意私聊都放行**（联调便利口径，上线前必须填）；④ 命令响应与 API 回包均 fire-and-forget（不等待 `send_*_msg` 的 `retcode`），发送失败只记日志；⑤ **真实 LLBot 事件字段 / token 握手 / 图片 URL 形态需本机联调实测**（源码核实 ≠ 实跑）。
- **本机联调实录（2026-12-08 21:34～21:51，用户 + L1）—— 全部通过**：
  - **LLBot 安装全程命令行化（无 GUI、不碰用户 QQ 账号）**：Desktop 包解压后 GUI 壳只跑了一次（自动下载内置 Node 26 到 `bin/llbot/node.exe`，之后不再需要 GUI）；核心用 `node.exe llbot-core.js --instance default` 跑。**WebUI API 鉴权 = `X-Webui-Token: sha256(<webui_token.txt>)`**（不是明文；首次用明文被拒「剩余尝试次数 2」后查源码 `hashPassword` 纠正）。插件经 `POST /api/market/install {name}` 安装：`plugin-nt-protocol@1.1.7` + `plugin-onebot11@1.2.0`。OneBot11 配置经 `PUT /api/plugins/<id>/config` 写入 `connect[{type:"ws",enable:true,host:"127.0.0.1",port:3001,messageFormat:"array",reportSelfMessage:false,token:""}]`。
  - **NTQQ 纯协议登录需 Auth Token**（`auth.luckylillia.com` / 国内镜像 `llbot.wumiao.wang`，GitHub 登录 + 申请审核制；`fetchSupportedProtocols` 无 token 返回 `no-token`）。用户自行申请到 Token（`C:\Users\Danil\Downloads\auth_token.txt`，269 字节）→ L1 写入 `bin/llbot/data/auth_token.txt` → `/api/auth-token/status` 返回 `validation:"valid"` → `/api/direct/supported-protocols` 返回 7 个协议 `source:"sign-server"`。
  - **扫码**：`GET /api/login-qrcode?refresh=1` 返回 `{qrcodeUrl, pngBase64QrcodeData, expireTime:180, pollTimeInterval:3}`；二维码 PNG 放桌面供用户用小号扫；`/api/login-info` 的 `uin`/`online` 变为真即成功（21:43:12，UIN 3559448155 Aurora）。**LLBot 登录路由前缀是 `/api/`**（不是 `/api/ntqq/`，首次 404）。
  - **登录后 OneBot11 插件自动 active**（依赖 `app`/`store`/`ntMsgApi` 等由登录态提供），`127.0.0.1:3001` 监听，日志 `OneBot V11 WebSocket server started`。
  - **网关联调**：`config.yaml` 追加 `qq:` 组（`enabled: true`、`admin_user_ids: [2317407549]` 大号、token 空），启动 `app/qq_bot.py` → `onebot connected`。用户用大号发：`/stats` → 回 `window_tokens: 2351 / active_cursor_id: 82 / memory_count: 11`（命令路径 + `barrier` ✅）；4 轮聊天全部回复，拆条按字数延迟（LLBot 日志 `send_private_msg` echo 2→3 间隔 2s、3→4 间隔 0s，短句延迟小，符合公式）；发 1 张图 → `memory/media/2026-12-08/5275976c0855.jpg`（82 KB）落盘，`raw_logs.jsonl #147` 的 `media_refs=['memory/media/2026-12-08/5275976c0855.jpg']`、`text=''`（D10 ✅）。网关日志**零 warning/error**；`raw_logs` 与终端聊天共用一份记忆（#141～#147）。
  - **重连实测**：LLBot 未起时启动网关 → `connect failed … retrying in 1/2/4 seconds`，退避序列与 PLAN 一致；LLBot 起后自动连上。
  - **冷启动全自动**：`PUT /api/plugins/<nt-protocol id>/config {autoLoginUin:"3559448155"}` 设自动登录后，`node llbot-core.js` 冷启动 **12 秒内**自动登录（无需扫码）→ 3001 监听 → 网关连上。快速登录信息 `isQuickLogin: true` 已在本地。
  - **落位**：LLBot 从 `.tmp/` 搬到 **`<repo_root>/llbot/`**（`.gitignore` 已忽略，含登录态/Token/插件）；新增 **`启动QQ机器人.bat`**（GBK + CRLF，与 `启动聊天.bat` 同款；先起 LLBot 核心再起网关，关窗口即停）；`config.yaml.bak-pre-qq` 备份已忽略。**用户不在时网关与 LLBot 均已停止**，用户自行双击 bat 启动。
  - **S5.26 前置补充**：服务器上 LLBot 需同一 Auth Token 文件 + 重新扫码（快速登录态不跨设备）；`deploy/README.md` 待补 LLBot CLI 启动方式与 WebUI Token 哈希鉴权说明。

**S5.25b QQ 侧开放全部管理员命令（`L1-20261208-220036-S5.25b`）—— L1 验收记录（沙箱 `wip/S5.25b` → 沙箱 commit `9dafc2f` → 主仓库 apply）**

- **需求来源**：S5.25 联调通过后用户问「QQ 不支持 evict 吗」，L1 解释是防误触的保守默认；用户拍板「你把所有指令都开放，我不在群里用」——**不加开关**，QQ 侧管理员命令与终端对等。**事实基线核实**：CLI 实际只有 6 个命令（`/stats /search /history /prompt /evict /exit`），`/reset` `/stop` **从未实现**（PLAN §6.4C 是设计稿，S5.18 记录「未新增」），本轮**不造新命令**。
- **范围**：白名单 2 文件全部命中、零越界（`+171 / −11`）；`config.py` / `config.example.yaml` / `session.py` / `core.py` / `cli_chat.py` / `qq_bot.py` **零 diff**，叶子数不变 52。
- **实现**（仅 `qq_gateway.py` +37）：import `format_evict`（复用，不复制）；`/evict` → `format_evict(core.evict(force=True))`（与 CLI 口径一致，`PagerError` 由 `core.evict` 包成 `CoreError` 走既有兜底）；`/exit` `/quit` → 先 `_send(target, "QQ 网关已停止")` → `_schedule_stop()`（`_stop_schedule_lock` + `_stop_scheduled` 保证只调度一次）→ 独立 `qq-exit` 线程 `sleep(0.5)` 后 `stop()`；返回空串，`_send_locked` 新增 `if not text: return` 守卫。**为什么必须独立线程**：`_handle_command` 运行在 recv 线程，同步 `stop()` 会关掉自己正在用的 ws 并让 `run()` 在 `handle_event` 栈内返回。LLBot 核心不随 `/exit` 退出（独立进程，由 bat 的 LLBot 窗口管理）。
- **L2 施工**：`coreloop/glm-5.4 --thinking medium`，**1 轮零返工、零停手**；L3 单次派发（`relay-codex/gpt-6.2-sol`，施工中 7 次 auto_retry 自愈，**未动订阅**）；全程 12 分钟，`exit=0`，看板 `L2`/`L3` 均 `MATCH`，无残留。
- **L1 验收**：主仓库 `git apply --check` 通过 → apply → **`<verify_cmd>` 连续 3 轮 506 passed / 0 failed（498 旧 + 8 新），`py_compile` 退出码 0**。测试改写 `test_admin_commands_barrier_precedes_send` 的 evict 分支（「不支持」→ `evict(force=True)` 断言，函数数不减），新增 6 函数（含参数化 8 条）：`/exit` 发 1 条通知 + `stop()` ≤1s 内恰 1 次 + `run()` 返回 0；`/reset` `/stop` `/foo` 落未知命令且零 evict/stop；非管理员 `/evict` `/exit` 进 `submit`；`/evict` 抛 `CoreError` 回固定文案进程不死。
- **已知限制**：① `/exit` 只停 Python 网关，**LLBot 核心继续跑**（小号仍在线），要完全停需关 bat 的 LLBot 窗口；② `stop()` 后 `run()` 返回 0，bat 显示「[网关已退出]」并 `pause`，不会自动关窗；③ `/exit` 通知发出后 0.5s 内若 LLBot 恰好断线，通知可能丢失（fire-and-forget，与所有出站一致）。

---

## 5. 已知风险与开放问题

| # | 风险 | 处置 |
| :--- | :--- | :--- |
| R1 | `ARCHITECTURE.md` 提到的模型（Gemini 4 Hydrogen / GLM-5.4 / MiniMax-M4）真实可用 model id 未实测 | **已回填（S6）**：`coreloop/glm-5.4` 经 `pi-probe` 多次 ALIVE，真机跑通主对话 + 提纯；Gemini 4 Hydrogen 未测（用户走 openai 协议）。**`coreloop/MiniMax-M4` key 池反复不稳**：2026-12-08 15:5x 起 `NOKEY` → 22:0x 短暂 `ALIVE`（用户切 `main_chat` 到 M4 并真调通「通了」）→ 22:2x 再度 `NOKEY`（503 No active API keys available for this group），已切回 GLM-5.4。**结论**：M4 只能做临时实验，不能当生产主对话；ARCHITECTURE §2.1「ALIVE 才允许切」规则有效但不充分（ALIVE 后几分钟就可能 NOKEY），切 M4 后要盯一轮再放心 |
| R2 | `tiktoken` 估算 ≠ Gemini 真实 token，35k 阈值可能偏早/偏晚 | D1 允许 config 切换；S6 记录偏差率，必要时加 `token_safety_factor`（新增字段需 L1 批准）。**S6 未测**：用户用 `1000/400` 调试值，未对比 GLM 真实 token；生产值 `35000/15000` 待长期使用后观察 |
| R3 | bge-m3 权重约 2GB，首次运行需下载；单测禁止加载 | 测试一律 `FakeEmbedder`；真实模型仅 S6 |
| R4 | ~~主仓库尚未 `git init`~~ **已消解**：主仓库已初始化（`c71cdc3`，分支 `main`，`core.autocrlf=false`，仓库级身份 `20051111 <20051111@users.noreply.github.com>`）。`memory/` 独立仓库按 D7 留待 v0.2 | 无需动作；L2 直接在 `main` 上作业 |
| R5 | 根目录 `AGENTS.md` 的 `<verify_cmd>` 含 `py_compile app/*.py`，Stage 0 之前 `app/` 为空会报错 | S0 必须创建 `app/__init__.py`（已在白名单） |
| R6 | `sim_threshold: 0.55` 是按 bge-m3 定的；实测改用 `intfloat/multilingual-e5-large` 后相似度基线偏高（无关句余弦 ≈ 0.81） | **已结案（S6，Qwen3-Embedding-0.6B）**：相关查询 cosine 0.505～0.709（`迪庆` 0.709 / `火星` 0.639 / `我之前去西安那次` 0.642 / `雪` 0.617），无关查询噪音底线 0.342～**0.511**（`你好` 最高）。两者在 0.50～0.51 重叠，**0.55 是安全下限，不得再降**；孤立地名（`西安` 0.505）低于阈值属模型特性，真实聊天用整句可命中（0.642）。**换 embedding 模型必须重跑此噪音测试** |
| R7 | `config.example.yaml` 的 `models.embedding: BAAI/bge-m3` 在 fastembed 0.9.1 下**启动即崩**（`not supported in TextEmbedding`） | 用户本地 `config.yaml` 已改 `intfloat/multilingual-e5-large`；模板待 L1 修订 |
| R8 | `MiniMax-M4` 拒绝 `reasoning_effort: none`（强制 adaptive thinking，报错 2013） | `models.disable_thinking_kwargs: false`（D16）；S1.5 断言 2「必须显式关 Thinking」对 M4 只能靠此开关绕过。**S6 已回填**：切回 GLM-5.4 后 `disable_thinking_kwargs: true` 生效，提纯响应干净无 reasoning 泄漏；M4 通道 NOKEY 期间此风险搁置 |
| R9 | **`fast_worker_a` 切 `relay-codex/gpt-6.2-sol`（用户 2026-12-08 22:4x 提出，当天搁置）** | **已核实事实**：① pi 的 `relay-codex` provider `baseUrl=https://ai.glasden.top/v1`、`api="openai-responses"`（**不是** chat/completions），key 在 `~/.pi/agent/models.json` providers.relay-codex.apiKey（67 字节，Bearer）；② 项目 `OpenAICompatClient` 走 `chat.completions.create()`——两条不同 API；③ **初步探测**（用 pi 配置里的 key，未写进 config）：`urllib` 直打被 Cloudflare 拒（`error code: 1010` = UA 拦截，非 key 问题）；改用 openai SDK 后 `chat.completions` 返回**空 choices**（`NoneType`）、`responses` 报 503 `session_auth_retry: bound session credential is transiently unavailable`（relay 站 session 瞬断，中转站今天本就不稳）；带 `reasoning_effort=none` 的重试被用户中止。**下一步**：① 先 `pi-probe relay-codex/gpt-6.2-sol` 等 ALIVE；② 用 openai SDK 重试 `chat.completions`，若仍空 choices 则 relay 只暴露 Responses API → 需给 `OpenAICompatClient` 加 `responses` 协议分支（或新建 `OpenAIResponsesClient`，D14 签名不变）；③ 通了再改 `config.yaml`：`endpoints.glm=https://ai.glasden.top/v1`、`api_keys.glm=<relay key>`、`models.fast_worker_a=gpt-6.2-sol`；④ 提纯 JSON 契约（v4 prompt）在新模型上要重新看配对档案验收。**注意**：ARCHITECTURE §2 定的 Fast Worker A 是 GLM-5.4，切 GPT 属架构变更，需同步改 ARCHITECTURE §2 表格 |

---

## 6. 待办（Backlog）—— 消息合并：动态防抖 + 乐观执行与在途抢占

> 用户已确认需求并拍板三条硬要求；**决定不做「HTTP 真打断」**，取消降级为「置标志 + 结果丢弃」。
> 换窗口接手时：先读本节，再读归档任务单 `.stage5_18_deferred_task.tmp.bak`（含完整白名单与测试清单）。

### 6.1 目标
在**没有客户端输入态（Typing）事件**的前提下，兼顾「单句低延迟」与「连发拆句高合并率」。

### 6.2 生命周期
1. **接入即落盘**：每条用户消息立即 `append(user M_i)` 写独立一行日志并进 `Pending Buffer`（抢占时无需回滚/重排）。
2. **规则动态防抖**（纯无状态字符串规则，按**最新一条**消息判定，判定顺序严格）：
   - **长窗口 `2.0 × base`**：`strip()` 为空；或整条只由媒体占位符构成（`^(?:\[[^\]]*\]|【[^】]*】|\s)+$`）；或以 `，、：…` 结尾；或以未完起手词开头（`在吗/等下/等等/顺便/对了/那个/还有/然后/其实/我想`，模块内 tuple 常量，不引外部词库）。
   - **短窗口 `0.5 × base`**：以 `？?！!。` 结尾；或 `len(stripped) >= 15`。
   - **默认 `1.0 × base`**：其余。
   - 新消息重置计时；`base_window` 为运行期参数（`run_repl(..., base_window=2.0)`），**不进 `config.yaml`**。
   - REPL 空回车 = **立即 Flush**（跳过剩余等待）；无 pending 时是 no-op。
3. **乐观执行 + 在途抢占**：窗口到期 → 锁定批次 → 启动 `In-Flight Task`（**生成过程中不输出**，完整生成后才进提交阶段）；提交前若来新消息 → **取消在途任务**、并入原批次、重启防抖。
4. **提交点不可中断**：进入「写 `assistant` 日志 + 发回复」后屏蔽取消，保证外部可见回复与本地日志原子一致。
5. **同一会话同一时刻最多 1 个在途任务**；新任务启动前必须确认被取消的旧任务已完成清理。

### 6.3 日志与检索契约（不变）
- N 行独立 `user` + 1 行 `assistant`；`msg_id` 连续；assistant 行 = 模型原始返回（D12）。
- 检索 query = **当前批次所有消息的拼接文本**（`"\n".join(batch)`，首句关键词不丢）。
- `ContextBuilder` 行为不变：批次前 k−1 条进 `history`，最后一条作当轮 `user_text`。

### 6.4 用户拍板的三条硬要求
- **A. HTTP 真实中断 → 已决定不做**。取消降级为「置 `cancel` 标志 + 丢弃未提交结果」（已发起的请求会跑完，代价是 token）。`app/llm.py` 若未来要做真中断：`chat()` 签名受 D14 约束**不得改**，应新增并列方法 `chat_cancellable(*, system_instruction, history, user_text, cancel)`；openai 路径用 `stream=True` + `stream.close()`（**已验证会关闭底层响应流**）；Gemini 路径需 `HttpOptions.httpx_client` 注入 + recording transport（SDK 迭代器 `close()` 不关底层流）。
- **B. 检索副作用隔离**：检索阶段**只读**（`Retriever.search(query, *, mark_accessed=True)` 新增开关，`False` 时不写库），返回命中 IDs；`mark_accessed` 延后到 **Commit Point**，与 `assistant` 日志同步执行（`BuiltContext.recalled_ids` 已现成）。`ContextBuilder.build(user_text, *, mark_accessed=True)` 透传。
- **C. 斜杠命令抢占顺序**：收到 `/` 开头命令 → **立即取消防抖定时器**；若 Pending Buffer 非空 → **同步等待其完成完整推理与 Commit** 后再执行命令；若命令是 `/reset` 或 `/stop` → **直接取消在途推理并清空缓冲，不触发额外 LLM 调用**。

### 6.5 模块职责与边界
| 模块 | 职责 | 边界 |
| :--- | :--- | :--- |
| `app/session.py`（**新建**） | `TurnCoordinator`：`submit/flush/barrier/close/is_busy` + `compute_window` 纯函数；单 worker 线程 + `queue.Queue` + `threading.Event` 取消信号 | **前端无关**（`on_user_message` / `on_reply` / `on_error` 三个回调；接 QQ Bot 只换回调）；**不得**在持锁时调回调或 `core.*` |
| `app/core.py` | 新增四阶段：`ingest_user`（落盘，不可取消）/ `prepare(joined_query, mark_accessed=False, cancel)` / `generate(ctx, cancel)` / `commit(ctx, reply)`（提交点，屏蔽取消） | `handle_turn` **一个字不改**（S5 契约）；`__init__` 可加可选 `clock` |
| `app/llm.py` | （本轮**不做**）`chat_cancellable` + `LLMCancelled` | `chat()` 签名不变（D14） |
| `app/retrieval.py` | `search(query, *, mark_accessed=True)` | 噪音门/锚点/双通道/去重逻辑不动 |
| `app/context_builder.py` | `build(user_text, *, mark_accessed=True)` 透传 | 其它逻辑不动 |
| `app/cli_chat.py` | 薄适配器：`run_repl` 读输入 → 空回车 `flush()` / `/` 命令 `barrier(abort=…)` / 普通文本 `submit()`；输出回调接现有 `emit`（保留 S5.13 提示符策略、S5.16 清行回显、S5.17 物理行前缀） | 忙碌判定改用 `coordinator.is_busy()` |

**回调线程归属（已裁决）**：`on_user_message` 在**调用 `submit()` 的前端线程**、锁外执行（它是「用户刚说完话」的本地回显，不能等可能阻塞在 `generate()` 的 worker）；`on_reply` / `on_error` 只在 worker 线程执行。`submit()` 内顺序钉死：① `ingest_user` → ② `on_user_message` → ③ 取锁取消在途（如需）→ ④ 入 buffer → ⑤ 重算 deadline → ⑥ 唤醒 worker。

### 6.6 零窗口 legacy 模式（已裁决）
`base_window <= 0` → **每条消息立即独立成批、不合批、不抢占**（只有 `barrier(abort=True)` 能取消）。现有 20 处 `run_repl(...)` 调用补 `base_window=0.0` 即可保持行为不变。

### 6.7 现有测试的适配（已核对 3 条相关测试）
- `test_appended_messages_are_processed_in_order` → **删除**（前提「三条各自成轮」不再成立），由 `tests/test_session.py` 的合并/抢占用例覆盖；另加 REPL 级回归 `test_sequential_submissions_keep_one_turn_each`（等上一轮提交后再送下一条，断言 3 次 LLM + `[user, assistant] * 3`）。
- `test_exit_waits_for_in_flight_turn` → **不冲突**（`/exit` 不是聊天消息、不落盘），断言不动。
- `test_worker_survives_single_turn_error` → 允许改同步方式（第 2 条等第 1 轮提交后再送），保留交错日志与 `calls == 2` 断言。
- S5.13 的 3 条提示符测试直接读 `cli_chat.queue.Queue` / `processing` → 允许改写为通过 `run_repl` 公开行为 + `coordinator.is_busy()` 观察，**保留原意图**。
- **即时落盘的必然推论**：在途期间新提交的消息先落盘，日志追加序只能是 `[user₁, user₂, assistant₁, assistant₂]`，**不可能**交错。

### 6.8 建议拆成两步（降低风险）
- **S5.18a 基础设施（不改现有行为）**：`retrieval.mark_accessed` 开关 + `context_builder` 透传 + `core` 四阶段方法 → 现有 217 条测试应保持全绿，可独立验收提交。
- **S5.18b 协调层**：`session.py` + `cli_chat` 适配 + 测试适配（见 6.7）。

### 6.9 其它待办
- 按 S6 实测的 `/search` 分数分布调整 `retrieval.sim_threshold`（当前 0.55 对 e5-large 偏低，见 R6）。
- `config.example.yaml` 的 `models.embedding` 待 L1 修订（见 R7）。

---

## 7. 断点交接（**已于 2026-12-08 13:55 解决**，S5.20 完工）

> ✅ **本节记录的历史断点已闭环**：S5.20 已提交 `87e5fe0`（331 passed / 0 failed），默认启动走 `input()` 路径可正常提交落盘。**以下 §7.1～§7.5 保留为历史记录**（描述 00:52 收线时的状态），当前真实状态见 **§7.8**。仍需遵守的只有 **§7.6 教训** 与 **§7.7 累积待办**。

### 7.1 断点时的仓库状态（**已过期**，现状见 §7.8）
- **已提交**：S5.18a `7d197c6` / S5.18b `a39517a` / docs `1d337fa` / S5.19 `e44cc64`。
- **工作区干净**，`HEAD = e44cc64`（`git status` 只剩开工前的 `.pi/settings.json` 与 `启动聊天.bat`）。
- ⚠️ **`HEAD` 的聊天不可用**：S5.19 的 `msvcrt` 接管输入行在真实中文 IME 下回车不提交（见 §7.2）。
- **应急恢复可用聊天**：`git checkout 1d337fa -- app/cli_chat.py`（跑 S5.18 输入层，每条必回；代价是"打字中途回复顶空行/吞名称"老 bug 回来）。**恢复新版**：`git checkout e44cc64 -- app/cli_chat.py`。

### 7.2 未解决问题（本轮断点）
- **现象**：用户实测——打字**能正常回显到屏幕**，但按回车后**消息不落盘、AI 完全不回复**。
- **硬证据**：聊天进程 00:36:27 启动（跑 `e44cc64`），`memory/raw_logs.jsonl` 最后写入仍停在 00:31:27（24 行），启动后 3 分 44 秒**零落盘**；进程 CPU 增量 0s（空等，不忙不崩）。
- **最可能根因**：**中文输入法组合态下回车被 IME 吃掉当"上屏"，不产生 `\r` 键事件**，`_RawLineEditor.read_line()` 永远收不到提交。S5.19 的 L2 只用合成 `INPUT_RECORD` 验证过字符通道，**验证不了真实 IME 的回车行为**（它自己在 §4 写了"真实 IME 手感需用户实测"）。
- **备选根因（下一轮必须一并排查）**：① Enter 分支 `with self._lock: return ...` 被 worker 线程 `show_output`/`finish_input` 持锁阻塞；② `_console.set_mode(original_mode & ~_ENABLE_PROCESSED_INPUT)` 关掉 `ENABLE_PROCESSED_INPUT` 后回车投递行为变化。

### 7.3 已下的裁决（S5.20 目标，下轮直接照做，不必重新设计）
1. **输入侧接管改默认关闭**：`_should_take_over` 默认返回 `False`，仅当显式设环境变量 `COMPANION_RAW_INPUT=1` 才启用接管。默认启动（`启动聊天.bat`，无环境变量）走 `input()` 路径，**必须能提交、落盘、收到回复**——最高优先级验收项。
2. **S5.19 的输出侧修复下沉到 `input()` 回退路径**（不能因输入侧回退而丢掉）：一次回复**单次原子写**（清行 + 整块 + 重画提示符与已输入内容，严禁逐行清行重画）；清行按**视觉行数**（`shutil.get_terminal_size()` + `unicodedata.east_asian_width` 判 `W`/`F` 为 2 列）；提交时由输出块自己换行，**不叠加额外换行**（无空行）；每条 assistant 物理行必须带说话人前缀。
3. **接管模式保留但非默认**：代码与 `tests/test_cli_input.py` 保留，`COMPANION_RAW_INPUT=1` 时行为与 S5.19 一致。
4. `app/session.py`（`TurnCoordinator` 公开 API 与 `compute_window`）、`app/core.py`、`app/llm.py`、`handle_turn` **一字不改**；**不得新增第三方依赖**。
5. **白名单**：仅 `app/cli_chat.py`、`tests/test_cli_input.py`、`tests/test_core.py`；越界即停手上报 L1。
6. **验收**：默认启动能提交落盘并收到回复；默认路径多行回复单次原子写、无空行、每行带前缀、已输入内容不被抹掉；`COMPANION_RAW_INPUT=1` 接管路径不回归；非 TTY / 无 `msvcrt` / 自定义 `input_fn` 三种回退不崩；**289 条测试全绿**（允许按"接管改默认关闭"调整断言，但须保留原断言意图）；`<verify_cmd>` 至少连续 2 轮全绿。

### 7.4 被中断的轮次（**不可信，需重跑**）
- **RunTag `L1-20261208-004000-S5.20`**：00:42 拉起（`coreloop/glm-5.4 --thinking medium`），**00:52 由 L1 主动收线**（向两个 JSONL 注入 `phase_done` → 只终止本线 4 个进程 → 看板优雅自闭）。L2 **未产出任务单、未 commit**，工作区无残留改动。
- **保留供排障**：`.agent-foreman.L1-20261208-004000-S5.20.jsonl`（15 MB）、`.agent-worker.L1-20261208-004000-S5.20.jsonl`、`.stage5_20_prompt.txt`、`.stage5_20_run.log`、`.agent-board-status.L1-20261208-004000-S5.20.jsonl`。
- 上一轮 `L1-20261207-233500-S5.19`（S5.19）**已验收通过**，产物已清理。

### 7.5 下次续跑步骤
1. 读本节 §7.2 / §7.3 + `.stage5_20_prompt.txt`。
2. `bash ~/.pi/agent/bin/pi-probe coreloop/glm-5.4` 探活（`bad=0` 才拉起）。
3. 4.1 单仓库锁自检 → **换全新 RunTag**（如 `L1-<yyyyMMdd-HHmmss>-S5.20`）拉起 L2，提示词**直接复用 `.stage5_20_prompt.txt`**（只把 RunTag / 脚本名换新）。
4. **施工期间不要启动聊天**（`app/cli_chat.py` 会被改，跑半成品会卡死）。
5. L2 退出后 L1 自查验收并汇报；通过后通知用户实测。

### 7.6 教训（务必遵守）
- **施工期间不要启动被改的程序**：本次用户 00:36 启动新版聊天，正好撞上 L3 刚改完的 `cli_chat.py`，表现为"死机"。以后 L1 派发涉及 `app/cli_chat.py` 的活时，必须先提醒用户"施工期间别开聊天"。
- **L3 读 `~/.pi/agent/rules/` 会误把自己当 L1 去接管流水线**（S5.19 出现过一次，零改动退出）。任务单顶部必须写死"层级自判"段，并**禁止 L3 读 `~/.pi/agent/rules/`**。
- **L2 拆单禁止混写"回退路径 `input()` 语义"与"接管路径自绘语义"**——S5.19 因此停手 5 次（判断全部正确，问题都在任务单）。
- **涉及终端输入层的改动必须默认关闭 + 留显式开关**：真实 IME 行为无法用合成 `INPUT_RECORD` 验证，只能靠真人实测。
- **L1 不得直接改业务源码**（§2.2 红线），哪怕用户口头说"你改代码就行"；走 L2 中转。

### 7.7 累积待办
- **S6 端到端实测**（唯一未勾里程碑，需真实 API Key + 真实 embedding + 真实写 `memory/`）。
- `config.example.yaml` 的 `models.embedding` 仍是 `BAAI/bge-m3`（fastembed 0.9.1 下**启动即崩**，R7）→ L1 改。
- `ARCHITECTURE.md` §3 补入 v0.1 新增模块表（§0.3 注明由 L1 收尾时同步）。
- `retrieval.sim_threshold: 0.55` 对 e5-large 偏低（R6），待 S6 实测 `/search` 分数分布后校准。
- `config.yaml` 仍是调试值 `1500 / 600`，S6 后改回 `35000 / 15000`。
- **输入顶到窗口底部时折行可见性**：S5.19 做了折行清行，但**没有**"输出前预留空间/滚屏保证输入行可见"的逻辑，需用户实测后决定是否单开 Stage。
- **短期跨会话衔接**（用户已批准写入架构，职责分工=不冲突）：已落到 `ARCHITECTURE.md` §5.3（`<recent_sessions>` 动态尾部注入 + `memory/session_summaries.jsonl` 滚动 1～3 条），**v0.2 归属，PLAN 未拆 Stage**（用户明确"没拆好就不必写"）。**注意：`ARCHITECTURE.md` 这部分改动尚未 commit。**

### 7.8 解决记录（2026-12-08 13:55）
- **S5.20 已完工**：`87e5fe0 fix: stage 5.20 输入侧接管改默认关闭（COMPANION_RAW_INPUT=1 才启用）+ 输出侧原子写下沉 input() 回退路径（331 tests green）`。
- **RunTag `L1-20261208-133500-S5.20`**：`exit=0`，PLAN §3 已勾 `- [x] S5.20`，任务单与 `.tmp/` 已清，看板已自闭。详细返工/裁决记录见 §4「S5.20 … L2 返工/裁决记录」。
- **现状**：默认 `启动聊天.bat`（无环境变量）走 `input()` 路径 → 可正常提交、落盘、回复，且保留 S5.19 的输出侧修复（单次原子写 / 视觉行清行 / 无空行 / 每行带前缀）。接管路径需 `set COMPANION_RAW_INPUT=1` 才启用。
- **仍待用户真机复测**：① 默认启动能否正常提交/落盘/回复；② 可选 `set COMPANION_RAW_INPUT=1` 验证接管路径在真实 IME 下的回车行为（若仍不提交，接管模式需改走 `ENABLE_VIRTUAL_TERMINAL_INPUT` / `ReadConsoleInputW` 方案，另开 Stage）。
- **被中断轮次的排障文件已按规则清理**（重跑验收通过后一并清理）：`L1-20261208-004000-S5.20` 与 `L1-20261208-133500-S5.20` 的 JSONL / run.sh / prompt / run.log / sidecar 均已删除。

---

## 8. 架构演进施工规划（四步融入：S5.21 & S5.25 & S7–S10）

> 将已拍板的 4 项工程架构改动纳入现有施工流水线，保持 v0.1 既有里程碑与测试隔离红线不被破坏。

### Stage 5.21 — 输出拆条兜底（v0.1 收尾补丁，插在 S6 之前）
- **白名单**：`app/core.py`、`tests/test_core.py`
- **改动内容**：
  1. 在 `split_bubbles` 按 `|||` 切分前，先将连续空行 `\n{2,}` 统一替换为 `|||`（保留单换行 `\n`，避免科普问答或列表排版被误拆）。
  2. 执行 `re.split(r"\|{3,}", ...)` → 对每条子消息执行 `.strip()`（清除首尾换行与空白）→ 过滤空片段。
  3. 保持 D12 不变量：`raw_logs.jsonl` 的 `assistant` 行仍原样记录模型原始返回，拆条仅作用于返回值。
- **验收断言**：覆盖 `\n|||`、`\n\n` 漏切、多连续空行 `\n\n\n`、段内单换行 `\n` 保留、纯空白片段过滤。

### Stage 5.22 — 归档备份与 `/evict` 强制执行（v0.1 收尾补丁，插在 S6 之前）
- **白名单**：`app/memory_pager.py`、`app/core.py`、`app/cli_chat.py`、`app/config.py`、`config.example.yaml`、`tests/test_memory_pager.py`、`tests/test_core.py`、`tests/test_config.py`（**本轮按 §6 施工隔离规范在沙箱内施工**；`config.example.yaml` 的模板改动与代码一并验证后 `git apply` 回主仓库）
- **改动内容**：
  1. **`/evict` 真正强制**：`MemoryPager.evict(*, force: bool = False)`——`force=True` 时**跳过 `should_evict()` 的 35k 门槛**直接切块归档；`CompanionCore.evict(force=...)` 透传；`cli_chat` 的 `/evict` 传 `force=True`；**自动换页路径（`core.py` 主链路与 `session.py`）保持 `force=False`**，仍受 35k 门槛约束。`find_boundary` 无断点 / 提纯失败时仍返回 `skipped`，不写坏库。
  2. **归档三步顺序**：① **先备份**——切出的原始记录（`window[:cut.cut_index]`）在提纯入库**之前**原样写入 `memory/archive/raw_logs.<unix_ts>.jsonl`（每行一条 JSON，字段与 `raw_logs.jsonl` 完全一致：`msg_id` / `ts` / `role` / `text` / `media_refs`）；**备份失败 → 整个 evict 中止**，不推进游标、不入库。② **再移出活跃窗口**——仅推进 `active_cursor_id` 至断点处，**`raw_logs.jsonl` 只增不改、一个字节不删**（全量流水账可追溯）。③ **再提纯入库**——按现有去重覆盖规则写 `episodic.db`。
  3. **备份滚动保留**：`config.yaml` 新增 `window.archive_backups`（**默认 5**）；**本轮同时在 `config.example.yaml` 补上该字段**，`app/config.py` 强校验为正整数；每次备份成功后清理 `memory/archive/` 中超出份数的**最旧**文件（按文件名时间戳）。
  4. **顺手修 R7（模板启动即崩）**：`config.example.yaml` 的 `models.embedding` 改为 `intfloat/multilingual-e5-large`（fastembed 0.9.1 不支持 `BAAI/bge-m3`），**并同步修正 `tests/test_config.py` 中断言旧模板值的用例**（含 `test_all_template_values` 与禁 `baai` 字面量的用例），保证最终 `<verify_cmd>` 全绿。
- **验收断言**：
  1. `/evict` 在**未超 35k** 时也能切块归档（`force` 生效）；自动换页路径仍受 35k 门槛（未超阈值不切）。
  2. 备份文件内容与切出的原始记录**逐行等价**；**备份先于入库与游标推进**（备份失败时游标与库均不变）。
  3. 滚动保留：连续写入 `N+2` 份后，`memory/archive/` 只剩**最新 N 份**（`N = window.archive_backups`）。
  4. evict 前后 `raw_logs.jsonl` 的**行数与内容完全不变**（只增不改红线）。
  5. `window.archive_backups` 缺失 / 非正整数 / 非整数时，`app/config.py` 必须显式抛错（不得静默默认值）。
  6. 现有测试全绿。
- **红线**：`handle_turn` 契约一字不改；`raw_logs.jsonl` 只增不改；`app/session.py`、`app/llm.py`、`app/context_builder.py`、`app/retrieval.py`、`app/store.py` 不得改动；测试一律 `tmp_path`，**严禁读写真实 `memory/` 与 `data/`**；禁真实网络 / 真实 LLM / 加载 fastembed；不新增依赖。

### Stage 5.23 — 归档配对档案与提纯可追溯（v0.1 收尾补丁，插在 S6 之前）
- **动机（用户实测反馈）**：S5.22 落地后首次 `/evict` 切出 8 条对话，提纯只产出 1 条且是「用户尚未说明…」这类**元信息**，真正的事实（用户在开发火星项目、浙江湿冷等）全部漏提；而 `_purify()` 的**原始响应既不落盘也不记日志**，无法判断是「模型没提」还是「校验器丢了候选」，也无法 A/B 对比 prompt 改动。用户要求：**提取后的原子事实与切下来的原料放在同一个文件里储存，方便调 prompt。**
- **白名单**：`app/memory_pager.py`、`tests/test_memory_pager.py`、`tests/test_core.py`（仅端到端断言）
- **改动内容**：
  1. **备份格式升级为配对档案**：文件改为 `memory/archive/<unix_ts>[-<n>].json`（**单个 JSON 文件**，不再是 jsonl；同秒冲突仍用 `-<n>` 后缀；S5.22 已生成的 `raw_logs.<ts>.jsonl` 不迁移、不删除），结构固定为：
     ```json
     {
       "archived_at": <int>, "cut_msg_id": <int>, "evicted_count": <int>,
       "model": "<fast_worker_a 模型名>", "purify_instruction_sha": "<PURIFY_INSTRUCTION 的 sha256 前 12 位>",
       "messages": [ {"msg_id","ts","role","text","media_refs"}, ... ],   // 原料，原样
       "purify_raw": "<模型原始响应字符串，未解析>",
       "facts": [ {"fact","category","importance","stamped","inserted_id","dedup": "insert"|"update"} ],
       "purify_error": null | "<失败原因>"
     }
     ```
  2. **写入时序（保证原料不丢）**：`_write_backup` 先写**只含 `messages` 的占位档案**（`facts: []`、`purify_raw: null`、`purify_error: null`，原子写 + fsync）→ 提纯 → 入库事务提交后**回填** `purify_raw` / `facts` / `purify_error` 并再次原子写。**备份失败仍中止 evict**（与 S5.22 一致）；`purify_failed` 时档案保留（`purify_error` 有值），游标不推进。
  3. **`_purify()` 返回值扩展**：除规范化事实列表外，同时返回**原始响应字符串**（内部用，不改公开签名语义）；`PURIFY_INSTRUCTION` 的 sha 指纹由调用方计算后写入档案。
  4. **滚动保留不变**：`_prune_backups` 对 `.json` 档案按 `(ts, n)` 排序，保留 `window.archive_backups` 份；旧的 `raw_logs.*.jsonl` 若也在 `archive/` 内，**不纳入新命名规则的淘汰**（只按新档案计数），避免误删 S5.22 产物。
  5. **`EvictResult.backup_path`** 仍指向档案路径；`format_evict` 输出不变。
- **验收断言**：
  1. 成功 evict 后档案结构完整：`messages` 与切出 chunk **逐条等价**；`purify_raw` 为模型原始响应；`facts` 与入库结果一致（`inserted_id` / `dedup` 对得上）。
  2. `purify_failed` 时档案存在、`messages` 完整、`purify_error` 非空、`facts: []`，且游标与库未变。
  3. 备份写入失败 → 整个 evict 中止（无半写文件）。
  4. 滚动保留：连续 `N+2` 次后只剩最新 `N` 份 `.json` 档案；同目录下的旧 `raw_logs.*.jsonl` **不被删除**。
  5. `purify_instruction_sha` 随 `PURIFY_INSTRUCTION` 变化而变化（换 prompt 一眼可分）。
  6. 现有测试全绿。
- **红线**：`handle_turn` 契约一字不改；`raw_logs.jsonl` 只增不改；`app/session.py`、`app/llm.py`、`app/context_builder.py`、`app/retrieval.py`、`app/store.py`、`app/cli_chat.py` 不得改动（**`PURIFY_INSTRUCTION` 本轮不动**，等用户看到配对档案、攒够样本后再针对性改，避免拍脑袋）；测试一律 `tmp_path`；禁真实网络 / 真实 LLM / 加载 fastembed；不新增依赖。
- **配套架构变更（L1 已落 ARCHITECTURE §2.1）**：`fast_worker_a` **默认 GLM-5.4**；`MiniMax-M4` 仅作可选替代，必须 `pi-probe` 返回 `ALIVE` 才可启用，`NOKEY`/`AUTH` 一律回退 GLM。用户 `config.yaml` 当前把 `fast_worker_a` 路由到 M4 且该通道 2026-12-08 多次 `NOKEY`，**S6 实测前应改回 GLM-5.4**。
- **S6 实测回填（2026-12-08 17:xx，用户真机）**：已通过——`/evict` 强制切块、自动换页触发与游标推进、不连续触发、归档三步 + 配对档案、`raw_logs` 不删行、提纯质量（用户自行调至 v3 `PURIFY_INSTRUCTION`，commit `bb256b5`，产出全为用户事实、无元信息、无助手内容）、`/prompt` 静态头部两轮逐字节相同。**未通过——`/search` 对“火星”“面馆”“git”“今天天气怎么样”全部返回未召回**，根因见 S5.24。

### Stage 5.24 — 噪音门误伤中文短词修复（v0.1 收尾补丁，插在 S6 之前）
- **动机（S6 实测发现）**：`app/retrieval.py:75` 噪音门判定 `len(clean_text(query)) <= noise_gate_max_len(4)` 按码点计数，**中文 2～4 字关键词（“火星”“面馆”“git”）被当作“早”“哈哈”类噪音直接跳过**，连 embedding 都不算。该阈值按英文 bge-m3 设计（4 个拉丁字符 ≈ 1 个短词），对中文伴侣聊天等于**检索层对短词失效**；且影响的不只是 `/search`，**AI 每轮后台召回同样被拦**（`<recalled_memories>` 恒空）。
- **白名单**：`app/retrieval.py`、`tests/test_retrieval.py`
- **改动内容**：
  1. **噪音门语义改为「只拦纯语气词」**：`clean_text` 后，若文本**非空且全部**由「单字语气词 / 应答词 / 标点 / emoji」构成 → 跳过检索；否则一律进入检索。判定用模块内常量集合 `_NOISE_TOKENS`（如 `早 嗯 哈 哈哈 行 好 哦 呵 呵呵 嘿 嘿嘿 呀 啊 呢 吧 嗯嗯 好吧 行吧 ok OK` 等，CJK 与常见拉丁应答均含），**不引外部词库**。
  2. **保留 `noise_gate_max_len` 对拉丁短词的语义**：纯 ASCII 查询仍按 `len(clean) <= noise_gate_max_len` 跳过（如 "ok" "hmm"），避免英文路径回归；**含 CJK 的查询不再受该长度阈值约束**。
  3. `clean_text` 不改；`anchor` 路由、双通道排序、去重逻辑**一字不动**。
  4. **`sim_threshold` 本轮不动**（R6 校准需先拿到 Qwen3 分数分布，待 S5.24 落地后用户 `/search` 收集数据再定）。
- **验收断言**：
  1. `"火星"` / `"面馆"` / `"git"` / `"那个项目"` **必须进入检索**（store 被调用、embedding 被计算）。
  2. `"早"` / `"哈哈"` / `"嗯嗯"` / `"。"` / `"👍"` / `""` **必须跳过**（不触 store、不算 embedding）。
  3. 纯 ASCII：`"ok"` / `"hmm"` 仍跳过（保留旧语义）；`"hello world"` 进入检索。
  4. 混合：`"火星项目"` / `"git rebase"` 进入检索。
  5. 现有测试全绿（含 `test_noise_gate_boundary` 按新语义调整断言，但须保留原意图：噪音不触 store）。
- **红线**：`handle_turn` 契约一字不改；`app/memory_pager.py`、`app/context_builder.py`、`app/store.py`、`app/cli_chat.py`、`config.example.yaml`、`config.yaml` 不得改动；测试一律 `tmp_path`；禁真实网络 / 真实 LLM / 加载 fastembed；不新增依赖。

### Stage 5.25 — QQ 网关薄适配器（v0.1.5，S6 之后、S7a 之前；本机 LLBot 全链路联调）
- **动机**：v0.1 底座已稳定（S6 真机实测通过），下一阶段 v0.2 的跨天摘要、睡眠节律等特性需要**真实长期在线**才能验证。因此先把第二个前端接上，在**本机**用真实 QQ 账号跑通全链路；Windows 服务器部署拆到 **S5.26**（本 Stage 验收通过后）。
- **用户拍板（2026-12-08）**：① 协议端 = **LLBot（LuckyLillia）的 OneBot 11 插件，正向 WebSocket**（NapCat 主仓库 2026-11-12 已「Ending」删源，不可选；官方 Bot API 个人开发者不能主动私聊，不适合单人伴侣场景）；② `websockets` 显式写进 `requirements.txt`（已是 `google-genai` 传递依赖，venv 内 17.4，**零新增下载**）；③ 回复延迟**按字数**；④ **先本机跑通再谈服务器**。管理员 QQ 号 = 用户大号；协议端登录用户**小号**（LLBot 官方提醒 Bot 号与常用号勿同 IP/设备）。
- **架构前提（已核实 2026-12-08）**：`app/session.py::TurnCoordinator` 已是前端无关的协调层（`submit(text, media)` / `flush()` / `barrier(abort=)` / `close()` / `is_busy()` + `on_user_message` / `on_reply` / `on_error` 三回调；`on_reply` 收到的是**模型原始返回**（含 `|||`）；`on_reply` / `on_error` 在 worker 线程执行且 `_notify` 已包 try/except；`on_user_message` 在调用 `submit()` 的前端线程执行）。`cli_chat.build_core()` 可被 `qq_bot.py` 直接 import 复用；`format_stats / format_search / format_history / format_prompt / format_evict` 五个纯函数可直接复用。`core.stats() / search() / history() / prompt_preview()` 只读方法现成。
- **OneBot v11 字段事实（LLBot `plugin-onebot11@1.2.0` 源码级核实，写进任务单，L3 不得自行假设）**：
  - **鉴权**：服务端 `authorize()` 先读 `Authorization` 头（`split("Bearer ").pop()`），无头则读 URL 查询参数 `access_token`；`token` 配置为空则跳过校验。→ 网关**同时带** `Authorization: Bearer <token>` 头（token 非空时）；token 错误 → 握手被拒（HTTP 403 → `websockets.InvalidStatus`）。
  - **事件**：顶层 `time / self_id / post_type`；`post_type ∈ {"message", "message_sent", "notice", "request", "meta_event"}`。**自身消息** `post_type="message_sent"`（`reportSelfMessage=false` 时根本不发）→ 网关**只处理 `post_type == "message"`**，天然免疫回环。
  - **消息事件**：`message_type ∈ {"private", "group"}`；`message_id`（哈希正整数，非连续）；`user_id`；群消息带 `group_id`；`message` 为**段数组**（`messageFormat:"array"` 默认）或 CQ 码字符串（`"string"`），并带 `message_format: "array"|"string"` 字段；`raw_message`；`sender{user_id, nickname}`（群消息另有 `card` / `role`）。私聊示例：`{"time":1718000000,"self_id":123456789,"post_type":"message","message_type":"private","sub_type":"friend","message_id":1001,"user_id":234567890,"message":[{"type":"text","data":{"text":"你好"}}],"raw_message":"你好","font":14,"sender":{"user_id":234567890,"nickname":"小明"},"message_format":"array"}`。
  - **元事件**：`post_type="meta_event"`，`meta_event_type ∈ {"heartbeat", "lifecycle"}`；心跳带 `status{online, good}` 与 `interval`（默认 60000 ms）。网关只刷新「上次心跳时间」供日志用，不做逻辑。
  - **上行动作**：`{"action": "<name>", "params": {...}, "echo": "<任意>"}`；响应 `{"status":"ok"|"failed","retcode":0|...,"data":{...},"message":"...","wording":"...","echo":<回显>}`（`echo` 为 null 时响应里省略该键）。`send_private_msg(user_id, message)` / `send_group_msg(group_id, message)`；`message` 可为字符串或段数组。
  - **图片段**：接收 `{"type":"image","data":{"file":"<文件名>","url":"<https://...>","file_size":N,"summary":"...","sub_type":N}}`；图片 URL 约 2 小时过期。发送时 `file` 可为本地路径 / `http(s)://` / `base64://`。
  - **`websockets 17.4`（本地源码核实）**：`websockets.sync.client.connect(uri, *, additional_headers=None, open_timeout=10, ping_interval=20, ping_timeout=20, close_timeout=10, max_size=2**20, ...)`；**必须用 `with connect(...) as ws:`**（不用 `with` 在 17.1+ 发 `DeprecationWarning`）；`recv()` Text 帧 → `str`；`send(str)`；**一个线程 `recv` + 另一个线程 `send` 允许**，各自不可并发；断开抛 `ConnectionClosed`（子类 `ConnectionClosedOK` / `ConnectionClosedError`）；连接失败抛 `InvalidURI` / `InvalidStatus`（握手非 101；`.response` 可取状态码） / `OSError`（含 `socket.gaierror`）/ `TimeoutError`。
- **白名单**：`app/adapters/__init__.py`（新建）、`app/adapters/qq_gateway.py`（新建）、`app/qq_bot.py`（新建，入口脚本）、`app/config.py`、`config.example.yaml`、`requirements.txt`、`tests/test_qq_gateway.py`（新建）、`tests/test_config.py`。**不动**：`app/session.py`、`app/core.py`、`app/cli_chat.py`、`app/llm.py`、`app/context_builder.py`、`app/retrieval.py`、`app/store.py`、`app/memory_pager.py`、`app/rawlog.py`、`.gitignore`。
- **依赖**：仅 `websockets>=13,<18`（显式声明，已是 `google-genai` 的传递依赖，版本范围与其 `websockets<18,>=13` 对齐）；**不装** `botpy` / `nonebot2` / `aiohttp` / `qq-botpy`。
- **改动内容**：
  1. **配置**：`config.example.yaml` 新增 `qq:` 组（10 叶子，总叶子 42 → **52**；`tests/test_config.py` 口径同步）：
     ```yaml
     qq:
       enabled: false                  # 默认关，部署/联调时显式开
       admin_user_ids: []              # 管理员 QQ 号（int 列表；只读斜杠命令只响应该列表）
       allow_private: true             # 是否响应私聊
       allow_group_ids: []             # 允许响应的群号（int 列表；空 = 不响应任何群）
       debounce_window: 2.0            # 传给 TurnCoordinator.base_window（秒，>=0；0 = 零窗口 legacy）
       onebot_ws_url: "ws://127.0.0.1:3001"   # 正向 WS；非空且以 ws:// 或 wss:// 开头
       onebot_access_token: ""         # 空 = 不带 Authorization 头
       reply_delay_base: 0.6           # 秒，>=0
       reply_delay_per_char: 0.04      # 秒/字符，>=0
       reply_delay_max: 4.0            # 秒，>=0；单条气泡延迟封顶
     ```
     `app/config.py` 新增冻结 dataclass `QQCfg`：`enabled: bool`、`admin_user_ids: tuple[int, ...]`、`allow_private: bool`、`allow_group_ids: tuple[int, ...]`、`debounce_window: float`、`onebot_ws_url: str`、`onebot_access_token: str`、`reply_delay_base: float`、`reply_delay_per_char: float`、`reply_delay_max: float`；`Config` 新增字段 `qq: QQCfg`（放最后）。**强校验**（在 `_read_leaf` 按 path 分支，**不得**复用现有 `float ∈ [0,1]` 规则）：`qq.*` 的 float 字段必须 `>= 0`（`math.isfinite`）；`admin_user_ids` / `allow_group_ids` 必须是 list（**允许为空**，与 `tuple[str, ...]` 的「非空」规则不同），元素必须是 `int` 且非 `bool`；`onebot_ws_url` 非空且以 `ws://` 或 `wss://` 开头；`onebot_access_token` 必须是 `str`（允许空）。
  2. **`app/adapters/qq_gateway.py`**：
     - `QQGateway(core, cfg, *, sleep=time.sleep, rng=random.Random(), ws_factory=None, downloader=None)`：构造时创建 `TurnCoordinator(core, base_window=cfg.qq.debounce_window, on_reply=self._on_reply, on_error=self._on_error)`（**不传 `on_user_message`**，QQ 侧无需回显）；`ws_factory` 为注入点（无参 callable 返回一个具备 `recv() -> str` / `send(str)` / `close()` 的对象，测试传假 WebSocket，**零网络**；生产用 `websockets.sync.client.connect` 的上下文管理器，`additional_headers={"Authorization": f"Bearer {token}"}` 仅在 token 非空时传，`max_size=None`）；`downloader` 为注入点（`Callable[[str], bytes]`，生产用 `urllib.request.urlopen`，测试传假函数）。
     - **入站 `handle_event(raw: str) -> None`**（纯函数化，便于测试）：`json.loads` 失败 → 日志 warning 返回。`post_type != "message"` → 忽略（`meta_event` 只更新 `_last_heartbeat`）。`message_type ∉ {"private","group"}` → 忽略。白名单判定（顺序钉死）：private → `allow_private` 且（`admin_user_ids` 非空 ⇒ `user_id ∈ admin_user_ids`；**`admin_user_ids` 为空时允许任意私聊**，便于首次联调）；group → `group_id ∈ allow_group_ids`。**非白名单 → `logger.info` 一行（含 `user_id`/`group_id`/长度，不记全文），不回复、不 submit**。
     - **文本提取**：`message` 为 list → 拼接所有 `type=="text"` 段的 `data.text`；`message` 为 str（CQ 码）→ 原样使用（v0.1.5 不解析 CQ 码，`message_format:"string"` 场景由用户在 LLBot 侧保持默认 `array`）。提取后 `strip()` 为空且无媒体 → 忽略。
     - **媒体落盘**：`message` 中的 `image` 段取 `data.url`（无 `url` 则取 `data.file` 记日志跳过）→ `downloader(url)` → 写入 `<memory_dir>/media/<YYYY-MM-DD>/<sha256[:12]>.<ext>`（`YYYY-MM-DD` 按 `config.timezone`；`ext` 从 URL 路径或 `Content-Type` 猜，猜不出用 `.bin`；目录 `mkdir(parents=True)`；文件已存在则跳过写入）。下载/写入任何异常 → `logger.warning`，该段丢弃，**不阻塞回复**。落盘后把**相对 `<repo_root>` 的 POSIX 路径**传入 `submit(media=[...])`（D10：只存路径）。`rawlog` 会拒绝含 `data:` / `base64,` 的文本，网关在 `submit` 前对 `media` 做同样断言（防御）。
     - **命令路由**：`text.startswith("/")` **且** `user_id ∈ admin_user_ids` **且** `admin_user_ids` 非空 → `coordinator.barrier()` 排空在途轮次 → 解析：`/stats` → `format_stats(core.stats())`；`/search <kw>` → `format_search(core.search(kw))`，缺参回「用法：/search <关键词>」；`/history [n]` → `format_history(core.history(n), cfg.timezone)`，`n` 非法回「用法：/history [正整数]，默认 20」，上限 500；`/prompt` → `format_prompt(core.prompt_preview())`；`/evict` `/reset` `/stop` `/exit` `/quit` → 固定文案「QQ 侧不支持该命令」且**不调用** `core.evict`；其它 `/xxx` → 「未知命令：/xxx」。命令结果以**纯文本**发回来源（私聊 → `send_private_msg(user_id)`；群 → `send_group_msg(group_id)`）。命令执行抛 `CoreError` / `LLMError` / `RawLogError` → 发「刚才出了点问题，稍后再试」+ 日志。**非管理员发 `/xxx` → 当普通聊天文本 `submit`**（不泄露命令存在性）。
     - **出站 `_on_reply(raw: str)`**（worker 线程）：`split_bubbles(raw)` → 逐条发送到**该轮次的目标**（网关内维护 `_pending_target: tuple[str, int] | None`：`submit` 时记 `("private"|"group", target_id)`，`on_reply` / `on_error` 时消费；单 worker 串行保证一一对应；`barrier()` 后清空）。每条之间 `sleep(delay)`，`delay = min(max, base + per_char × len(bubble))`，再乘 `(1 ± 0.2 × rng.random())` 做抖动；**首条不延迟**。发送用 `_send(target, text)`：`ws.send(json.dumps({"action": ..., "params": {...}, "echo": f"{seq}"}))`，不等待响应（fire-and-forget，`recv` 线程收到带 `echo` 的响应只记 debug 日志）。
     - **`_on_error(message: str)`**：发送固定文案「刚才出了点问题，稍后再试」到 `_pending_target`；`message` 只进日志（**不向 QQ 泄露异常细节**）。
     - **发送串行化**：`threading.Lock` 包住 `ws.send` + `sleep` 序列；`ws.send` 抛任何异常 → `logger.warning`，继续发下一条（不杀 worker）。
     - **连接循环 `run() -> int`**：`while not self._stopped:` → `ws_factory()` 建连 → 在**独立线程**跑 `_recv_loop(ws)`（`recv()` 阻塞，每条交给 `handle_event`；`ConnectionClosed` / `OSError` 退出循环）→ 主线程 `self._stop_event.wait()`；断开后：若握手抛 `InvalidStatus` 且状态码 ∈ {401, 403} → `logger.error` 并 **`return 2`（退出进程，不重连）**；其它异常 → 指数退避 `min(60, 2 ** attempt)` 秒（`attempt` 从 0 起：1,2,4,8,16,32,60,60…），用注入的 `sleep`；成功建连后 `attempt` 归零。`stop()` 置 `_stop_event` → `coordinator.close()`（内部 `barrier` 语义，等在途轮次完成）→ `ws.close()`。
     - **日志**：`logging.getLogger(__name__)`；建连/断开/重连 attempt 各一行 info；**禁止 `print`**（D9）。
  3. **`app/qq_bot.py`（入口）**：`main() -> int`：`load_config()` → 若 `not cfg.qq.enabled` → `print("QQ 网关未启用（qq.enabled=false）")` 返回 **0**（不建连接、不加载 fastembed）；否则 `build_core()`（复用 `cli_chat.build_core`）→ `_configure_logging(core.config.logging)`（复用 `cli_chat._configure_logging`）→ `QQGateway(core, core.config)` → `with core.store:` → `gateway.run()` → 捕获 `KeyboardInterrupt` → `gateway.stop()` → 返回 0。`ConfigError` / `CoreError` / `OSError` → `print(f"启动失败：{exc}", file=sys.stderr)` 返回 1。支持 `python app/qq_bot.py` 与 `python -m app.qq_bot` 两种启动方式（与 `cli_chat.py` 同款 `sys.path` 处理）。
- **验收断言**（全部单测用假 WebSocket + `FakeClient` + 假 downloader，conftest 网络阻断不触发；真实连接仅 integration）：
  1. **零网络**：全部单测不触发 `RuntimeError("network disabled in unit tests")`。
  2. **投递契约**：假 WebSocket 收到一条合法私聊 `message` 事件 → `coordinator.submit` 被调用恰 1 次且文本相等；`FakeClient` 返回 `"a|||bb|||ccc"` → 假 WebSocket 发送恰 3 条 `send_private_msg`，`params.message` 依次为 `"a" / "bb" / "ccc"`；注入的 `sleep` 调用序列恰 2 次（首条不延迟），两次的值分别落在 `min(max, base+2×per_char)×[0.8,1.2]` 与 `min(max, base+3×per_char)×[0.8,1.2]` 区间（用固定种子 `rng` 断言精确值）；每条 `echo` 非空且互不相同。
  3. **白名单**：非管理员私聊（`admin_user_ids=[1]`，来信 `user_id=2`）→ `submit` 计数 0、零发送；`allow_group_ids=[]` 时的群消息 → 0；`allow_private=false` 时的私聊 → 0；`admin_user_ids=[]` 时任意私聊 → `submit` 计数 1（联调便利口径）。
  4. **只读命令**：管理员 `/stats` → `barrier` 被调用（注入的假 coordinator 记录）先于发送；发回文本含 `window_tokens:` / `active_cursor_id:` / `memory_count:` 三项；`FakeClient` 调用增量 0。管理员 `/evict` → 回「QQ 侧不支持该命令」且 `core.evict` **未被调用**（monkeypatch 为 `pytest.fail`）。非管理员发 `/stats` → 当普通文本进 `submit`，零命令发送。
  5. **错误隔离**：`on_error("RuntimeError: boom")` → 发送恰 1 条固定文案，文案**不含** `RuntimeError` / `boom`；`FakeClient` 抛异常后下一条消息仍能正常 `submit` 并收到回复。
  6. **配置强校验**：`qq.onebot_ws_url` 为 `""` / `"http://x"` → `ConfigError`；`reply_delay_base: -0.1` → `ConfigError`；`reply_delay_per_char: "0.04"`（字符串）→ `ConfigError`；`admin_user_ids: [1, "2"]` → `ConfigError`；`admin_user_ids: [True]` → `ConfigError`；`enabled: "false"`（字符串）→ `ConfigError`；`allow_group_ids: []` 合法。`enabled=false` 时 `qq_bot.main()` 返回 0 且 `ws_factory` / `build_core` 均未被调用（monkeypatch 为 `pytest.fail`）。
  7. **媒体不读文件（D10）**：图片段事件 → `downloader` 被调用恰 1 次且参数为 `data.url`；落盘文件字节 == downloader 返回值；`submit` 收到的 `media` 为**相对路径字符串**且不含 `data:` / `base64,`；`downloader` 抛异常 → `submit` 仍被调用且 `media == []`。
  8. **回环免疫**：`post_type="message_sent"` / `"notice"` / `"request"` / `"meta_event"` 事件 → `submit` 计数 0、零发送。
  9. **重连**：假 `ws_factory` 第 1 次抛 `ConnectionClosedError`、第 2 次成功 → 注入 `sleep` 收到 `1.0`（首次退避）后第 2 次建连成功；连续失败 7 次 → `sleep` 序列为 `1,2,4,8,16,32,60`（封顶）。`InvalidStatus` 且 `response.status_code == 403` → `run()` 返回 **2** 且 `sleep` 零调用。
  10. **叶子计数**：`config.example.yaml` 叶子恰 **52**；`test_leaf_set_matches_dataclass_fields_both_ways` 双向相等；`test_all_template_values` 补 10 项默认值断言。
  11. 现有 410 全绿；`handle_turn` 签名一字不改；`app/session.py` / `app/core.py` / `app/cli_chat.py` **零 diff**（L2 用 `git diff --stat` 断言）。
- **停手上报条件**：需要改 `app/session.py` / `core.py` / `cli_chat.py`（如装配逻辑无法复用）；`websockets.sync` 的上下文管理器无法用 `ws_factory` 注入点模拟；OneBot 事件的真实字段与上述事实表不符（以真实联调为准，L3 不得自行猜测）。
- **本机联调（L2 验收通过后，用户 + L1，非 L3 任务）**：① 用户安装 LLBot Desktop（`LuckyLillia-Desktop-win-x64.zip` v9.0.12）→ 小号扫码 → WebUI（默认 `127.0.0.1:3080`）从插件市场装 `OneBot 11` 插件 → 新建**正向 WS 服务端** `127.0.0.1:3001` + 任意 token + `messageFormat: array` + `reportSelfMessage: false`；② 用户在 `config.yaml` 填 `qq.enabled: true`、`admin_user_ids: [<大号>]`、`onebot_access_token`；③ L1 启动 `.venv/Scripts/python.exe app/qq_bot.py`；④ 用户用大号发 `/stats`（应回三项）与一句话（应正常回复、拆条按字数延迟）；⑤ 发一张图片 → `memory/media/<日期>/` 出现文件、`raw_logs.jsonl` 的 `media_refs` 为路径；⑥ 验收记录回填本节。**L1 不碰用户 QQ 账号、不替用户运行 LLBot 安装包。**

### Stage 5.25b — QQ 侧开放全部管理员命令（v0.1.5 补丁，S5.25 联调后用户增量需求）
- **动机**：用户是唯一使用者、不在群里用机器人；希望 QQ 侧拥有与终端**完全对等**的管理员命令，终端可以不开。S5.25 把 `/evict` `/exit` 列为 QQ 侧禁用是防误触的保守默认，现在撤销。**不加开关**（用户拍板）。
- **事实基线（2026-12-08 核实 `app/cli_chat.py`）**：CLI 实际只有 6 个命令：`/stats` `/search <kw>` `/history [n]` `/prompt` `/evict` `/exit`（`/quit` 同义）。**`/reset` `/stop` 从未实现**（PLAN §6.4C 是设计稿，S5.18 记录「未新增」）——本轮**不造新命令**，保持「未知命令」口径。
- **白名单**：`app/adapters/qq_gateway.py`、`tests/test_qq_gateway.py`（2 文件；**不动** `config.py` / `config.example.yaml` / `session.py` / `core.py` / `cli_chat.py`；叶子数不变 52）。
- **改动**（仅 `qq_gateway.py`）：
  1. `from app.cli_chat import format_evict`（已存在，直接复用）。
  2. `_handle_command`：`/evict` → `format_evict(self._core.evict(force=True))`（与 CLI 口径一致：强制跳过 35k 门槛；`EvictResult`/`PagerError` 由既有 `except (CoreError, LLMError, RawLogError)` 兜底——**核实**：`core.evict` 已把 `PagerError` 包成 `CoreError`）。
  3. `/exit` `/quit` → **优雅停机**：发送一条「QQ 网关已停止」给来源 → 在**独立线程**延迟 0.5s 调 `self.stop()`（不能在 `_handle_command` 里同步 stop：它运行在 recv 线程，`stop()` 会 `coordinator.close()` + `ws.close()`，而 `on_reply` 回调正是从这个线程的 `handle_event` 上下文里发出的——同步关会把自己正在用的 ws 关掉）。`run()` 在 `stop()` 后返回 0 → `qq_bot.main()` 退出 → bat 窗口显示「[网关已退出]」。**LLBot 核心不随之退出**（它是独立进程，由 bat 的 LLBot 窗口管理）。
  4. 删除固定文案「QQ 侧不支持该命令」的分支；`/reset` `/stop` 等落「未知命令：/xxx」。
- **验收断言**：① 管理员 `/evict` → `core.evict` 被调用恰 1 次且 `force is True`，回复文本 == `format_evict(<返回值>)`；② 管理员 `/exit` → 发送恰 1 条「QQ 网关已停止」到来源，且 `stop()` 在 ≤1s 内被调用恰 1 次（注入 `sleep` 记录；用假 `stop` 计数），`run()` 返回 0；③ 管理员 `/reset` `/stop` `/foo` → 「未知命令：/xxx」且 `core.evict` / `stop` 零调用；④ 非管理员发 `/evict` `/exit` → 当普通文本进 `submit`（零 evict、零 stop）；⑤ `/evict` 抛 `CoreError` → 回「刚才出了点问题，稍后再试」且进程不死；⑥ 现有 498 中 `test_admin_commands_barrier_precedes_send` 的 evict 分支按新口径改写（原「不支持」断言 → `evict(force=True)` 断言），测试数不减；⑦ 现有测试全绿；`session.py` / `core.py` / `cli_chat.py` / `config.py` 零 diff。
- **停手上报条件**：`format_evict` import 造成循环依赖；`stop()` 在 recv 线程调用导致死锁或 `run()` 不返回（需改线程模型）。

### Stage 5.26 — Windows 服务器部署（v0.1.5，S5.25 本机联调通过后）
- **范围**：`deploy/windows/install.ps1`（计划任务 `CompanionQQBot`：开机自启 + 崩溃重启 + 工作目录 = 仓库根，执行 `.venv\Scripts\python.exe app\qq_bot.py`）、`deploy/windows/memory_backup.ps1`（`memory/` 独立 Git 初始化 + `git add -A && git commit -m "auto <ts>"`，计划任务每小时）、`deploy/windows/uninstall.ps1`、`deploy/README.md`（服务器清单：`git pull` → 放 `config.yaml`（生产阈值 `35000/15000` + `qq.enabled: true`）→ `uv` 装依赖 → 装 LLBot → 注册计划任务 → 管理员 QQ 发 `/stats` 验证）。全部为 L1 轨道 A 直办（不触碰 `app/` / `tests/`）。
- **前置**：S5.25 联调记录回填完毕；服务器上 LLBot 与本机 LLBot 配置口径一致。

### Stage 7a — KV Cache 保序校验 + `<recent_sessions>` 近况摘要（v0.2，不依赖状态机）
- **白名单**：`app/context_builder.py`、`app/session_digest.py`（**新建**）、`app/cli_chat.py`、`tests/test_context_builder.py`、`tests/test_session_digest.py`（**新建**）
- **改动内容**：
  1. **Prompt 组装顺序巩固（保 KV Cache）**：固定按 `静态前缀（SOUL.md + USER.md）→ 动态记忆区 → 当日对话流水` 拼装，动态内容绝不前置；加「`system_instruction` 字节全等」断言（跨轮 / 跨会话）。
  2. **取消对可信静态文件的 `xml_escape`**（L1 已决策）：`SOUL.md` / `USER.md` 由用户手写、可信，**不再转义**（避免 `<examples>` 等标签变成 `&lt;`）；`<recalled_memories>` / `<recent_sessions>` / `<turn_context>` / 用户输入等**动态内容仍必须转义**。
  3. **`<recent_sessions>` 近况连续性摘要**（替代原三件套中不依赖日结的那一件）：
     - **触发时机**：仅在会话退出路径（`/exit` / `/quit` / EOF / `KeyboardInterrupt`）触发，**不依赖 `SLEEPING` 状态机**；本次会话 `user` 消息数 ≥ `MIN_TURNS=3` 才生成，否则不调模型、不写文件。
     - **生成**：GLM-5.4（显式关 Thinking）压成一条**第三人称短摘要**（≤ 200 字，只写事实与近况，不编造，不含敏感串）。
     - **存储**：`memory/session_summaries.jsonl`，滚动保留最近 **3** 条；独立文件，**不动 `raw_logs.jsonl`**。
     - **注入**：动态尾部、最新用户消息之前，与 `<recalled_memories>` / `<turn_context>` 同级新增 `<recent_sessions>` 块（每条一行 `- [YYYY-MM-DD HH:MM] 摘要`，按 `config.timezone`）；无摘要时**不输出该块**。**严禁进 `system_instruction`**。
     - **开关**：环境变量 `COMPANION_SESSION_DIGEST=0` 完全关闭（默认开启）。
     - **失败降级**：生成失败绝不阻塞退出，不写坏文件，记 warning 后正常退出。
  4. **与周期蒸馏分工（不冲突）**：蒸馏写 `USER.md` `[Shared_Glossary]`/`[Current_Context]` = 长期共识（静态、跨周）；本模块 = 近况（动态尾部、跨天）。
- **验收断言**：① `system_instruction` 不含 `&lt;`/`&gt;`，且含原始 `<examples>` 标签；动态区含转义后的用户输入；② 退出且 user≥3 → 生成 1 条摘要、文件滚动 ≤3；user<3 或开关关闭 → 不生成不写文件；③ 生成失败 → 正常退出；④ `<recent_sessions>` 位置在最新用户消息之前、`system_instruction` 字节不变；⑤ 无摘要文件 → 不输出该块；⑥ 现有测试全绿。
- **红线**：`handle_turn` 契约一字不改；`raw_logs.jsonl` 只增不改；`app/session.py`、`app/core.py`、`app/memory_pager.py`、`app/store.py`、`app/llm.py`、`config.example.yaml` 不得改动；不新增依赖；测试一律 `tmp_path`；禁真实网络 / 真实 LLM / 加载 fastembed。

### Stage 8 — 双通道原子化向量库（v0.2；**锚点路由保留**）
- **白名单**：`app/store.py`、`app/retrieval.py`、`app/memory_pager.py`、`app/llm.py`、`app/config.py`、`config.example.yaml`、`tests/test_store.py`、`tests/test_retrieval.py`、`tests/test_memory_pager.py`、`tests/test_config.py`
- **L1 决策（2026-12-08）**：
  - **锚点路由（§5.1 第三层）保留不废**。理由：锚点与向量召回互补——「上次那事怎么样了」这类**无关键词查询**向量召回天然弱，锚点放宽阈值正是补这个；S6 实测锚点路由无问题。原「废除硬编码 if/else 词典」指的是 v0.1 从未存在的网关词典，**无代码可废**。私有黑话收编进 `glossary` 通道照做。
  - **Schema 变更采用「同表加列」而非拆表**（降低迁移风险，`retrieval` 排序逻辑复用）：`memories` 新增 `channel TEXT NOT NULL DEFAULT 'event'`（枚举 `event` | `glossary`）、`chunk_id TEXT`、`ts INTEGER`（精确事件时间戳，由提纯阶段「相对时间绝对化」产出）、`aliases TEXT NOT NULL DEFAULT '[]'`（JSON 数组，glossary 专用）。**迁移**：现有行自动落 `channel='event'`、`aliases='[]'`；启动时按 `PRAGMA table_info` 判断缺列则 `ALTER TABLE ADD COLUMN`（幂等）。
- **改动内容**：
  1. **单次原子化 LLM 双通道分流**：提纯 prompt（`PURIFY_INSTRUCTION` 升级为 v5）一次调用完成去噪、指代消解、相对时间绝对化（如「昨天」→ 具体 `ts`），输出结构化 JSON，每条带 `channel` 字段：`event`（一次性情景事实）或 `glossary`（私有词条：`{"term","aliases":[],"definition"}`）。
  2. **`events` 通道**：直接追加写入；检索叠加时间衰减；支持**按时间邻域回捞**（命中某条 event 时，把同 `chunk_id` 或 `|Δts|` ≤ 阈值的相邻 event 一并带入，最多 2 条）。
  3. **`glossary` 通道**：走 Upsert（`term` 精确匹配或 cosine > 0.88 则覆盖更新）；**豁免时间衰减**（排序时不计 recency 项）；入库文本采用 `词条 + 别名列表 + 定义` 拼接加固稠密召回；表结构预留 FTS5/BM25（本轮不实现，只留注释与列）。
  4. **`config.example.yaml`** 新增 `retrieval.event_neighbor_window_seconds`（默认 1800）与 `retrieval.event_neighbor_max`（默认 2）。
- **验收断言**：① 迁移幂等（旧库启动自动补列，重复启动不报错）；② 提纯输出含 `channel`，校验器按通道分别校验字段；③ `event` 入库带 `chunk_id`/`ts`，`glossary` 入库带 `aliases`；④ 时间邻域回捞：命中 event 时相邻 event 被带入且不超 `event_neighbor_max`；⑤ `glossary` 排序不受 `created_at` 影响（新建与 30 天前同分）；⑥ `glossary` Upsert：同 `term` 二次提纯覆盖而非新增；⑦ 现有测试全绿。
- **红线**：`handle_turn` 契约一字不改；`raw_logs.jsonl` 只增不改；`app/session.py`、`app/core.py`、`app/context_builder.py`、`app/cli_chat.py` 不得改动（`PURIFY_INSTRUCTION` 定义处在 `cli_chat.py`，本轮**由 L1 先行把常量迁至 `app/memory_pager.py` 或新建 `app/prompts.py`** 后再派，否则白名单冲突）；不新增依赖；测试一律 `tmp_path`；禁真实网络 / 真实 LLM / 加载 fastembed。

### Stage 9 — 睡眠状态机与防抖层阻塞网关（v0.3）
- **预计白名单**：`app/session.py`、`app/core.py`、`app/store.py`、`app/cli_chat.py`、`tests/test_session.py`、`tests/test_core.py`
- **改动内容**：
  1. **全局单例锁 + 状态机（`AWAKE` / `SLEEPING`）**：向主模型开放轻量工具 `set_presence(state="sleeping", wake_at=...)`，前置挂载在输入防抖（debounce）层。
  2. **真实睡眠阻塞**：进入 `SLEEPING` 后前端仍允许正常发消息，但网关不触发主 LLM 推理，消息直接压入 `pending_inbox` 队列；待次日起床节点带时间戳打包消费并已读回复，彻底解决“说了晚安仍随叫随到”的破功问题。

### Stage 7b — 睡眠节律日结 + `<mood_momentum>` + 日内高水位安全阀（v0.3，**必须在 S9 之后**）
- **前置依赖**：S9 的 `AWAKE`/`SLEEPING` 状态机与 `set_presence` 工具已落地（日结触发条件「进入 `SLEEPING` 且静默后」依赖它）。
- **预计白名单**：`app/context_builder.py`、`app/memory_pager.py`、`app/session.py`、`app/store.py`、`app/config.py`、`app/session_digest.py`、`tests/test_context_builder.py`、`tests/test_memory_pager.py`、`tests/test_session_digest.py`
- **改动内容**：
  1. **按睡眠节律切分上下文**：进入 `SLEEPING` 且静默后触发日结归档，一次性完成「长期记忆提炼（复用 S8 双通道）+ 昨日摘要生成（复用 S7a 的 `session_digest`，触发点从退出改为日结）+ 情绪残余结算 + 推进游标清空当日流水」。**S7a 的退出触发保留**作为兜底（未进入 `SLEEPING` 就关窗也能有摘要）。
  2. **`<mood_momentum>` 情绪残余**：日结时由 GLM-5.4 评估当晚情绪状态（枚举 + 强度 1～5）与衰减时长，写 `system_state`（或独立表），次日拼入动态尾部；衰减到期自动不注入。
  3. **日内高水位安全阀**：单日 `raw_logs` 超 `daily_high_watermark`（默认 120 条）时折叠前半天流水（生成摘要推进游标，不删行）。
- **验收断言**：① `SLEEPING` + 静默 → 日结触发一次且仅一次；② `AWAKE` 期间不触发；③ 情绪残余写库、次日注入、到期不注入；④ 高水位触发折叠且 `raw_logs` 行数不变；⑤ 现有测试全绿。
- **红线**：同 S7a；另 **`raw_logs.jsonl` 只增不改**（折叠 = 推进游标 + 摘要，不删行）。

### Stage 10 — 真实世界信号流与外部内容源接入（v0.4）
- **预计白名单**：新增信号/内容适配器模块（如 `app/signals/` 或 `adapters/`）、`app/context_builder.py`、`app/config.py` 及对应单测
- **改动内容**：
  1. 不做后台随机编造日常的假事件池，改为接入两条真实数据流：
     - **用户本地真实状态暗线**：浙江实时天气、跑步导出数据、PC 端深夜代码/构建活跃状态（以极低侵入暗线注入，避免“精准监控感”）。
     - **真实外部内容源**：符合她审美品味的真实 RSS 文章与独立音乐库，让她能把真实存在的歌和文章分享给你，用真实共同经历逐步沉淀她的“过去”。

