# Companion-Core

> **v0.3.1 · GNU AGPL-3.0**  
> 单机运行、数据主权 100% 本地化的长期 AI 伴侣核心引擎。既可通过内置终端 CLI 与 QQ 网关（OneBot v11）独立运行，也作为独立闭源桌面客户端 `companion-core-client` 的开源内核库（`from app.bootstrap import build_runtime`）提供完整运行时装配。

零重型框架，纯 Python（SQLite + JSONL），聚焦解决长期对话中的三大痛点：**上下文腐烂（Context Rot）、人设漂移（Persona Drift）与延迟/成本失控**。

![Companion-Core 架构概览](core_graph.svg)

---

## 核心特性

- **虚拟内存换页 + 双通道向量库 + C7 v8 三项分流**：
  - 活跃窗口达到 `35k` token 时按完整 `(User, Assistant)` 轮次软硬对齐切出最旧约 `15k` 对话（保留约 `20k` 热对话防断片）；启用 `night_digest` Mod 时自动转为每日夜间反刍后统一换页（`window.nightly_evict_replaces_threshold`）。
  - **`event`（情景事件）**：带绝对日期/时间戳与切块标识，支持「时间衰减 + 访问抗衰减 + 邻域回捞」。
  - **`glossary`（私有词条）**：按词条名与相似度双阈值 Upsert 覆盖更新，**豁免时间衰减**，走独立召回池并叠加 SQLite **FTS5（trigram）+ 向量混合候选补充**。
  - **C7 v8 三项分流（`c7_enabled` / `c7e_enabled`）**：支持将切块分流提纯为 `hard_fact`（近期硬事实）、`profile`（用户画像增量队列，夜间确定性日结写入 `USER.md` 前强制 `memory/` git 备份）与 `episode`（常规情景/词条），**对 `agy_cli` 与 `openai` 双提纯后端等价生效**。
  - **三层漏斗毫秒级检索 & 离线补齐**：噪音门 → 双通道语义检索（近期 + 远期 + 词条池 + 邻域回捞）→ 内存锚点意图路由；提纯后端临时不可用时原文标 `pending` 落盘，恢复后自动或经 `/purify` 补齐。
- **Prompt Cache 锁死 + 可控 Thinking + B6 四层防泄露护栏**：
  - `SOUL.md` 与 `USER.md` 静态锁死在 `system_instruction` 头部（可信静态文件不做 XML 转义），跨轮逐字节稳定吃满 KV Cache；OpenAI 兼容中转另支持显式 Prompt Cache 策略（`models.main_chat_prompt_cache`: `openrouter` / `key` / `both`，遇 400 自动回退）。
  - 动态内容（`<recalled_memories>`、`<glossary>`、`<recent_sessions>`、`<turn_context>` 与 Mod 注入块）统一挂在最新用户消息前并严格转义；连续 6h 空闲自动生成近况摘要衔接跨天聊天。
  - **主对话可控 Thinking + 自适应降级**：由 `models.main_chat_thinking_effort`（`none` / `low` / `medium` / `high`）驱动；`none` 时旁路护栏与旧基线逐字节一致，**非 `none` 时代码强制启用 B6 四层防泄露护栏**（① `<bubble>` 白名单提取 + 无标签回退 `|||`、② 解析层隔离 `reasoning_content`、③ `</think>` 硬截断、④ 发送侧元叙事熔断 + 空结果静默重试 1 次）。同步支持寒暄回合自动免思考降级（`main_chat_adaptive_thinking`）与连发打断流式止损（`main_chat_stream_cancel`）；后台 Worker 默认显式关思考，并支持通过 `background_thinking_effort` 适配物理上拒绝关闭思考的模型。
- **K-06 工具调用式联网 & Auto-Fallback**：
  - OpenAI 协议下开启 `models.main_chat_web_search: true` 后，引擎挂载标准 `web_search` function tool，由模型自主决定是否触发搜索、引擎直连外部搜索 API（`COMPANION_SEARCH_PROVIDER=serper|tavily` + `COMPANION_SEARCH_API_KEY`）并回灌结果，不依赖易被中转站静默丢弃的私有联网字段。
  - 主链路 **Auto-Fallback**（`fallback.*`）：主模型连续失败或单次超时时自动切换备用槽位重试本轮，恢复后自动归零。
- **多模态输入直读与短描述**：
  - 基于 `app/capabilities.py` 能力协商与 `chat_rich()` 并列契约，支持图片、表情包与语音原件当轮直读（语音经惰性加载的 PyAV 解码并受时长/字节闸门约束），内核同步产出短描述归档于 `memory/media/`；`raw_logs.jsonl` 仅记录本地路径与元信息，**严禁存入 Base64**。关闭态或纯文本模型下零行为变更。
- **BYOK 1-Key 开箱 + 双轨 Embedding + 维度锁与 Re-embed**：
  - 使用 `config.byok.example.yaml`，仅填写 `api_keys.gemini` 与 `models.main_chat` 即可跑通主对话、换页提纯、近况摘要与 Mod 后台全链路（`background_api` 默认继承主对话槽位）。
  - Embedding 支持本地 CPU `fastembed`（默认 `Qwen/Qwen3-Embedding-0.6B`，1024 维）与远程 OpenAI 兼容 `/embeddings`（`embedding_backend.kind: openai_api`）双轨切换；启动时校验 `embedding_model` / `embedding_dim` 维度锁严防混用，提供离线工具 `python -m app.reembed` 与终端内 `/reembed [dry]` 重算全部向量。
- **12 挂钩 Mod 宿主 + 9 个随版内置 Mod**：
  - `app/mod_host.py` 提供 **12 个标准挂钩**：① 生命周期、② 动态区注入槽位、③ 只读数据口、④ 隔离自有存储、⑤ 主动出站通道、⑥ 单线程调度宿主、⑦ 统一异常隔离、⑧ 推理闸门与 `pending_inbox` 水位、⑨ 模型后端注册口、⑩ 媒体服务口、⑪ Mod 间只读状态与事件协作口、⑫ 动态规则匹配总线（CC-11）。**宿主与全部 Mod 出厂默认关闭，关闭态零行为变更**。
  - 随版内置 **9 个可用 Mod**（均默认关闭，按需在 `config/mods/<name>.yaml` 启用）：

| Mod | 管理命令 | 核心能力 |
| :--- | :--- | :--- |
| **`mood_climate`** | `/mood` | 双轴情绪气候（心情 + 社交粘人度），隔夜留有余温并响应互动反馈 |
| **`weather_sense`** | `/weather` | 纯规则零 LLM 异常气象感知（温差/恶劣天气）与按需问天气 |
| **`life_calendar`** | `/cal` | 法定节假日调休与个人纪念日/日程，支持挂载 `night_digest` 自动提取 |
| **`sleep_rhythm`** | `/sleep` | 围绕作息睡眠周期的在场节律、睡前收敛、底线离线与醒来通读补课 |
| **`routine_keeper`** | `/remind` | 准点单次强托付提醒与周期习惯守护 |
| **`night_digest`** | `/night_digest` | 睡后/定时全天一次统一夜间反刍，同时担任其它 Mod 的夜间任务卡总线 |
| **`mind_spark`** | `/spark` | 短期挂念回响、统一外部引信枢纽、四道活人滤网与近期硬事实提醒 |
| **`shared_shelf`** | `/shelf` | 共同书影音游架（夜间预制精炼词条，白天经规则匹配轻量注入） |
| **`link_reader`** | `/link` | 当轮 URL 正文代读与追问窗口检索摘录 |

> 注：`mods/web_surfer/` 当前仍处规划搁置阶段（仅含设计文档）。Mod 接口规范与完整演进记录见 [`mods/MODLIST.md`](mods/MODLIST.md) 与 [`mods/MOD_SPEC.md`](mods/MOD_SPEC.md)。

---

## 5 分钟快速开始（BYOK 推荐）

### 1. 环境与安装

需要 Python 3.12（推荐使用 `uv` 管理虚拟环境），支持 Windows / Linux / macOS：

```bash
git clone https://github.com/20051111/companion-core
cd companion-core

# Windows
uv venv .venv --python 3.12
uv pip install -r requirements.txt --python .venv/Scripts/python.exe

# Linux / macOS
uv venv .venv --python 3.12
uv pip install -r requirements.txt --python .venv/bin/python
```

### 2. 配置（1-Key BYOK 最小起步）

```bash
# Windows (CMD / PowerShell)
copy config.byok.example.yaml config.yaml

# Linux / macOS
cp config.byok.example.yaml config.yaml
```

编辑 `config.yaml`（已被 `.gitignore` 忽略，严禁提交入库），最少只需填写两处即可跑通全链路：
- `api_keys.gemini`：填入 Google AI Studio Key（或任意 OpenAI 兼容服务商 Key）
- `models.main_chat`：填入目标主对话模型 ID
- 若使用 OpenAI 兼容中转或自建端点，额外将 `models.main_chat_protocol` 改为 `openai` 并在 `endpoints.gemini` 填入 `base_url` 即可（全量配置项说明见 [`config.example.yaml`](config.example.yaml)）。

> - 首次使用本地 `fastembed`（`Qwen/Qwen3-Embedding-0.6B`）会自动下载权重；国内网络环境可设 `HF_ENDPOINT=https://hf-mirror.com`，或改用 `embedding_backend.kind: openai_api` 远程向量服务。
> - **Linux / Docker 容器部署**：强烈建议显式设置环境变量 `TZ=Asia/Shanghai`（或你的目标时区），避免容器默认 UTC 与 `config.yaml` 中 `timezone` 错位。

### 3. 初始化人设与用户档案

从脱敏模板复制到 `memory/` 目录（复制后请删除文件顶部的 `<!-- -->` 注释块，避免注释进入 `system_instruction`）：

```bash
mkdir -p memory
cp templates/SOUL.example.md memory/SOUL.md
cp templates/USER.example.md memory/USER.md
```

### 4. 三种启动方式

- **终端 CLI**：Windows 可直接双击 `启动聊天.bat`，或命令行运行：
  ```bash
  .venv/Scripts/python.exe app/cli_chat.py
  # Linux / macOS: .venv/bin/python app/cli_chat.py
  ```
- **QQ 网关（OneBot v11）**：部署协议端（推荐 [LLBot](https://github.com/LLOneBot/LLOneBot)，兼容 NapCat / Lagrange）并开启正向 WebSocket `127.0.0.1:3001`，在 `config.yaml` 开启 `qq.enabled: true` 与 `qq.admin_user_ids`，运行 `启动QQ机器人.bat` 或 `.venv/Scripts/python.exe app/qq_bot.py`（服务器长期部署详见 [`deploy/README.md`](deploy/README.md)）。
- **作为 Python 引擎库嵌入**（独立客户端 / 自定义适配器）：
  ```python
  from app.bootstrap import build_runtime

  runtime = build_runtime("config.yaml")
  try:
      bubbles = runtime.core.handle_turn("你好")
  finally:
      runtime.close()
  ```

---

## 斜杠命令

### 核心与管理命令

| 命令 | 作用 | 可用端 |
| :--- | :--- | :--- |
| `/stats` | 查看活跃窗口 token 数、游标、记忆总量与 `event`/`glossary` 分布、兜底状态 | CLI / QQ 管理员 |
| `/search <关键词>` | 检索本地向量库，展示命中通道、余弦相似度与综合分数 | CLI / QQ 管理员 |
| `/history [n]` | 查看最近 `n` 条原始对话流水账（默认 20，上限 500） | CLI / QQ 管理员 |
| `/prompt` | 预览上一轮发给主模型的完整 Prompt 与 XML 标签边界 | CLI / QQ 管理员 |
| `/evict` | 强制切块归档并触发记忆提纯（不看 35k 门槛） | CLI / QQ 管理员 |
| `/snapshot [dry]` | 一致性导出记忆快照并推送至私有 Git 仓库；`dry` 仅本地导出不推送 | CLI / QQ 管理员 |
| `/exit` / `/quit` | 优雅退出（QQ 侧仅停止网关进程，协议端继续运行） | CLI / QQ 管理员 |
| `/purify` | 手动补齐因离线或故障延迟缓存的待提纯归档 | 仅 CLI |
| `/digest [now]` | 查看当前近况摘要；加 `now` 立即触发生成并返回状态码 | 仅 CLI |
| `/reembed [dry]` | 运行中按当前 Embedding 后端重算向量库；`dry` 仅预览条数（启动前维度锁不匹配时请离线执行 `python -m app.reembed --config config.yaml`） | 仅 CLI |

### 宿主与 Mod 管理员命令

启用 `mod_host.enabled: true`（及 `admin_commands_enabled: true`）且对应 Mod 开启时可用（CLI 与 QQ 管理员通用）：

- **宿主规则总线透视**：`/match test <文本>`（测试 CC-11 动态规则匹配命中情况）
- **内置 Mod 专属命令**：`/mood`、`/weather`、`/cal`、`/sleep`、`/remind`、`/night_digest`、`/spark`、`/shelf`、`/link`

---

## 目录结构

```text
companion-core/
├── app/
│   ├── bootstrap.py            # 单工作区运行时装配入口（build_runtime，供客户端/嵌入方使用）
│   ├── core.py                 # 协议无关核心入口 handle_turn / prepare-generate-commit / B6 护栏与拆条
│   ├── session.py              # TurnCoordinator：防抖、连发合批、打断抢占、推理闸门与 pending_inbox
│   ├── context_builder.py      # XML 语义边界、Prompt Cache 静态头锁死与动态区拼装
│   ├── retrieval.py            # 三层漏斗检索（噪音门 / 双通道 + 邻域回捞 + glossary FTS5 / 锚点路由）
│   ├── memory_pager.py         # 35k/15k 软硬对齐换页、提纯入库（含 C7 v8 三项分流）与 defer/drain 补齐
│   ├── purify_v8.py            # C7 v8 提纯契约（hard_fact / profile / episode）与双后端适配
│   ├── hard_facts.py           # 近期硬事实存储与过期管理
│   ├── profile_*.py / daily_settlement.py / deterministic_state.py  # 画像增量队列、夜间日结与确定性状态
│   ├── session_digest.py       # 6h 空闲近况摘要生成与滚动存储（<recent_sessions>）
│   ├── async_worker.py         # 单线程后台调度器（pending drain / 摘要 / Mod 定时任务 / memory Git 备份）
│   ├── mod_host.py             # 12 挂钩 Mod 宿主、隔离存储校验、Mod 间协作与 CC-11 规则匹配总线
│   ├── llm.py / web_tools.py / tool_search.py  # ChatClient（Google / OpenAI / Agy CLI）、K-06 联网工具与流式止损
│   ├── outbound_guard.py       # B6 四层防泄露护栏（<bubble> 白名单 / </think> 截断 / 元叙事熔断）
│   ├── embedder.py / reembed.py # 双轨 Embedding（fastembed / openai_api）、维度锁与离线/在线 Re-embed
│   ├── capabilities.py / media.py / media_descriptions.py / media_service.py  # 多模态协商、媒体库与 PyAV 语音处理
│   ├── store.py / rawlog.py / prompts.py / snapshot.py / commands.py / config.py
│   ├── cli_chat.py / qq_bot.py / adapters/qq_gateway.py  # 终端 CLI 与 QQ OneBot v11 薄适配器
├── config/mods/                # Mod 声明模板（*.example.yaml 入库，本地 *.yaml 忽略）
├── mods/                       # 9 个内置 Mod 源码 + MODLIST.md / MOD_SPEC.md / AGENTS.md 规范文档
├── templates/                  # 脱敏人设与用户画像模板（SOUL.example.md / USER.example.md）
├── deploy/                     # Windows 服务器部署脚本、计划任务、本地覆盖模板与自检工具
├── tests/                      # 全离线隔离单元测试套件（零网络、零真实模型、tmp_path 隔离）
├── memory/                     # [本地忽略，独立 Git 仓库] SOUL.md / USER.md / raw_logs.jsonl / media/ / archive/
├── data/                       # [本地忽略] episodic.db / snapshot.json / 日志等运行态文件
└── modsdata/                   # [本地忽略] Mod 隔离运行态数据
```

---

## 测试

全部常规单元测试均在离线隔离环境下运行（阻断网络、注入 Fake Client / Fake Embedder、`tmp_path` 隔离，绝不触碰根目录 `memory/` 与 `data/`）：

```bash
.venv/Scripts/python.exe -m pytest -q -m "not integration"
.venv/Scripts/python.exe -m py_compile app/*.py
```

涉及真实 API 或完整本地 Embedding 权重的端到端用例均标记 `@pytest.mark.integration`，默认跳过。

---

## 数据主权与安全边界

- **100% 本地化**：原始对话流水账（`memory/raw_logs.jsonl`）、向量与状态库（`data/episodic.db`）、人设档案（`memory/SOUL.md` / `USER.md`）、近况摘要与 Mod 运行态数据全部保存在本地。
- **双仓库隔离**：主代码仓库 `.gitignore` 强制忽略 `config.yaml`、`memory/`、`data/`、`modsdata/`、`config/mods/*.yaml`、`.env`、`*.db`、`*.jsonl`；`memory/` 可作为独立 Git 仓库定时自动 commit，支持随时回滚。
- **日志只增不改与媒体解耦**：`raw_logs.jsonl` 仅追加写入；媒体文件独立落盘于 `memory/media/`，日志内严禁写入 Base64。
- **快照安全网**：`/snapshot` 内置密钥正则扫描（命中即中止）、扩展名白名单、单文件 20 MB 上限与 `GIT_ASKPASS` 凭据隔离，凭据永不进命令行或日志。

---

## 版本路线图

| 版本 | 定位与核心内容 | 状态 |
| :--- | :--- | :--- |
| **v0.1** | 伪无限上下文底座：`handle_turn`、35k/15k 换页、三层漏斗检索、Prompt Cache 锁死、防抖合批与终端 CLI | ✅ 已完成 |
| **v0.1.5** | QQ 网关薄适配器（OneBot v11）与 Windows 服务器部署方案 | ✅ 已完成 |
| **v0.1.6** | 提纯契约加固、指令注册表与 `/snapshot` 私有仓库一致性快照推送 | ✅ 已完成 |
| **v0.2** | 双通道向量库（`event` + FTS5 `glossary`）、6h 空闲近况摘要、回复清洗、后台异步代谢 + Auto-Fallback、Mod 宿主骨架 | ✅ 已完成 |
| **v0.3** | 多模态输入直读（图片/语音 PyAV + 短描述）、能力协商、12 挂钩 Mod 宿主与 9 个随版内置 Mod、C7 v8 记忆双轨 | ✅ 已完成 |
| **v0.3.1** | BYOK 1-Key 开箱模板、双轨 Embedding + 维度锁与 Re-embed、可控 Thinking + B6 四层防泄露护栏、K-06 工具调用式联网、C7 双后端等价、`build_runtime` 引擎库化与 AGPL-3.0 开源 | ✅ 当前版本 |
| **v0.4** | 内核侧 Headless Docker + MCP 工具沙箱（按需唤醒、默认关闭）；Mod 侧更多真实世界信号流扩展 | 规划中 |

---

## 相关文档

- 架构设计与演进记录：[`ARCHITECTURE.md`](ARCHITECTURE.md)
- BYOK 最小配置模板：[`config.byok.example.yaml`](config.byok.example.yaml) · 全量配置模板：[`config.example.yaml`](config.example.yaml)
- Windows 服务器部署与运维指南：[`deploy/README.md`](deploy/README.md)
- Mod 清单、接口标准与声明约定：[`mods/MODLIST.md`](mods/MODLIST.md) · [`mods/MOD_SPEC.md`](mods/MOD_SPEC.md) · [`mods/README.md`](mods/README.md) · [`config/mods/README.md`](config/mods/README.md)

## License

**本引擎仓自 v0.3.1 起采用 [GNU AGPL-3.0](LICENSE) 开源**（历史版本标签仍为 MIT 授权）。

- 版权：Copyright (c) 2026 Companion-Core contributors。
- 官方独立桌面客户端（Web / PWA + 玻璃盒面板 + 一键安装包）为闭源免费自用成品，单独发布于 `companion-core-client`，不含本仓源码；本仓 AGPL-3.0 授权不影响用户自行部署与二次开发本仓代码的合法权利。
