# Companion-Core

> **当前版本：v0.2**。单机运行、数据主权 100% 本地化的长期 AI 伴侣后端。
> 采用 **「虚拟内存换页 + 双通道本地向量库 + 近况连续性摘要 + Prompt Cache 头部锁死 + 后台异步代谢 + 可插拔 Mod 宿主」** 架构，聚焦解决长期对话中的三大痛点：**上下文腐烂（Context Rot）、人设漂移（Persona Drift）与延迟/成本失控**。

零重型框架，纯 Python，SQLite + JSONL。主对话支持原生 Google `google-genai` SDK 与任意 OpenAI 兼容 `/chat/completions` 接口自由切换。

---

## 核心特性

- **虚拟内存换页与双通道长期记忆**：活跃窗口累计达 35k token 时，按完整 `(User, Assistant)` 轮次软硬对齐切出最旧约 15k 对话（保留约 20k 热对话防断片），由后台提纯为两类记忆存入本地 SQLite：
  - **`event`（情景事件）**：带绝对日期/时间戳与切块标识，支持「时间衰减 + 访问抗衰减 + 邻域回捞」，还原同一段对话的完整上下文。
  - **`glossary`（私有词条）**：按词条名与相似度双阈值 Upsert 覆盖更新，**豁免时间衰减**，走独立召回池，并叠加 SQLite **FTS5（trigram）+ 向量混合候选补充**。
  - **三层漏斗毫秒级本地检索**：语气词噪音门 → 双通道语义检索（近期衰减 + 远期拼图 + 独立词条池 + 邻域回捞）→ 内存锚点意图路由（回溯 / 决策）。
  - **离线缓存与补齐**：提纯后端（支持 `agy` CLI 或 OpenAI 兼容端点）临时不可用时，归档原文自动标 `pending` 落盘，游标照常推进不撑爆窗口；连通后由后台或 `/purify` 自动补齐。
- **跨会话近况连续性与时间感知**：
  - 连续 6 小时无新消息时，后台自动生成单行第三人称近况摘要写入 `memory/session_summaries.jsonl`（滚动保留最近 3 条），经 `<recent_sessions>` 注入动态区，跨天聊天自然衔接。
  - 历史用户消息带不可变时间锚点与沉默间隔标记（≥ 20 分钟），`<turn_context>` 附带当前时间、上一条消息时间与节奏提示，避免跨长时间沉默后的时间线错位。
- **人设稳定与 Prompt Cache 锁死**：`SOUL.md` 与 `USER.md` 静态锁死在 `system_instruction` 头部（可信静态文件不做 XML 转义），跨轮逐字节不变吃满 KV Cache；召回记忆（`<recalled_memories>`、`<glossary>`）、近况摘要（`<recent_sessions>`）、时间锚点（`<turn_context>`）及 Mod 动态块一律挂在最新用户消息之前并严格转义。
- **类真人聊天体验与回复卫生**：
  - `TurnCoordinator` 提供动态防抖、连发合批与在途抢占，连续发多句会合并为一轮再回复。
  - 支持 5 项可选确定性回复清洗开关（`output.*`，默认全关保原文）与 `|||` 拆条兜底，QQ 侧按字数自然延迟逐条发送气泡。
- **双前端共用核心**：协议无关核心 `handle_turn` + `TurnCoordinator`，终端 CLI（`app/cli_chat.py`）与 QQ 网关（`app/qq_bot.py`，OneBot v11 正向 WebSocket，适配 LLBot / NapCat / Lagrange）共用一份记忆与指令注册表。
- **后台异步代谢、安全拦截与容灾兜底**：
  - 单线程后台调度器（`async_worker`，默认关闭）：定期补齐待提纯归档、轮询空闲近况摘要、在独立 `memory/` 仓库自动执行 `git commit`（不触碰主仓库）。
  - 后台输出确定性红线拦截：拦截凭据泄漏、系统提示泄漏、身份出戏与指令回声，命中即不入库并推进游标防卡死，绝不干扰主对话。
  - 主链路 **Auto-Fallback**（`fallback.*`，默认关闭）：主模型连续失败或单次超时时自动切换备用槽位重试本轮，恢复后自动归零。
- **记忆快照推送（`/snapshot`）**：终端或 QQ 管理员发送 `/snapshot`（或 `/snapshot dry`），经 `sqlite3` backup 一致性导出向量库，连同人设、对话流水账、归档与 Mod 配置/数据推送至 GitHub **私有**仓库；内置密钥扫描、扩展名白名单、单文件 20 MB 上限与 `GIT_ASKPASS` 凭据隔离。
- **可插拔 Mod 宿主（9 挂钩）**：`app/mod_host.py` 提供生命周期、动态区注入槽位、只读数据口、隔离自有存储、主动出站通道、单线程调度宿主、统一异常隔离、推理闸门（含 `pending_inbox` 水位）与模型后端注册口，并预留能力协商接口。**宿主及所有 Mod 出厂默认关闭，关闭态零行为变更**。

---

## 快速开始

### 1. 环境与安装

需要 Python 3.12（推荐 `uv` 管理虚拟环境），Windows / Linux / macOS 均可运行（终端输入层 IME 优化仅 Windows）。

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

### 2. 配置

```bash
cp config.example.yaml config.yaml
```

编辑 `config.yaml`（已被 `.gitignore` 忽略，严禁提交入库），按需填写以下核心字段（全量说明见 [`config.example.yaml`](config.example.yaml)）：

| 配置节 / 字段 | 说明 |
| :--- | :--- |
| `api_keys.*` / `endpoints.*` | 主对话、提纯及灾备槽位的 API Key 与服务端点（OpenAI 兼容端点需填 `base_url`） |
| `models.main_chat` | 主对话模型 ID（代码中绝不硬编码模型名） |
| `models.main_chat_protocol` | 主对话协议：`google`（原生 `google-genai` SDK，默认）或 `openai`（任意 OpenAI 兼容服务，此时 `endpoints.gemini` 必填） |
| `models.disable_thinking_kwargs` | `openai` 协议下是否显式传关闭 Thinking 参数；严格服务商拒绝未知字段时改为 `false` |
| `models.fast_worker_a` / `purify_backend.*` | 记忆提纯与近况摘要后端：默认 `agy_cli`（配合 `models.fast_worker_a_effort`），也可切 `openai` |
| `models.embedding` | 本地 CPU Embedding 模型，默认 `Qwen/Qwen3-Embedding-0.6B`（首次运行自动下载；国内环境可设 `HF_ENDPOINT=https://hf-mirror.com`） |
| `window.*` | 活跃窗口硬上限与切出目标（生产默认 `35000 / 15000`，本地调试可调低至 `1500 / 600`） |
| `retrieval.*` / `pager.*` | 三层漏斗阈值、双通道 `event` 邻域回捞与 `glossary` FTS5 / Upsert 参数 |
| `output.*` / `fallback.*` / `async_worker.*` / `mod_host.*` | v0.2 新增可选功能节（回复清洗、主链路兜底、后台代谢、Mod 宿主），**全部带默认值且默认关闭**，旧版 `config.yaml` 无需补字段即可启动 |
| `logging.turn_diagnostics` | 设为 `true` 时每轮输出 1 条诊断 JSON 日志（窗口范围、游标、召回 ID、间隔秒数），不进模型上下文 |

> `/snapshot` 不占 `config.yaml` 字段，单独读取 `data/snapshot.json` 与 `data/snapshot_token.txt`（均在 `.gitignore` 中）。

### 3. 编写人设与用户档案

在 `memory/` 目录下手写两个纯文本 XML 文件（写法与约束见 [`ARCHITECTURE.md`](ARCHITECTURE.md) §4.2 与 §7）：

```text
memory/
├── SOUL.md     # 人设（四段式 XML：<identity> <world_anchors> <behavioral_rules> <protocol> + <examples>）
└── USER.md     # 极简常驻用户画像（<user_profile>：<name> <location> <background> <schedule> <interests> <communication>）
```

> 私有黑话与个人项目词条无需手动维护在 `USER.md` 中，交由 v0.2 `glossary` 通道自动沉淀与更新。

### 4. 启动运行

- **终端 CLI**：双击 `启动聊天.bat`，或执行：
  ```bash
  .venv/Scripts/python.exe app/cli_chat.py
  ```
- **QQ 机器人（OneBot v11）**：
  1. 部署 OneBot v11 协议端（推荐 [LLBot](https://github.com/LLOneBot/LLOneBot)，也兼容 NapCat / Lagrange），登录小号并开启正向 WebSocket 服务端 `127.0.0.1:3001`。
  2. 在 `config.yaml` 中设置 `qq.enabled: true`、`qq.admin_user_ids: [<你的管理员 QQ 号>]`。
  3. 双击 `启动QQ机器人.bat`，或执行 `.venv/Scripts/python.exe app/qq_bot.py`。

Windows 服务器长期运行部署（计划任务、`deploy/local.bat` 本地覆盖、`memory/` 独立定时备份、`agy` 部署前自检）详见 [`deploy/README.md`](deploy/README.md)。

---

## 斜杠命令

| 命令 | 作用 | 可用端 |
| :--- | :--- | :--- |
| `/stats` | 查看活跃窗口 token 数、游标、`memory_count`、`event`/`glossary` 分布与兜底状态 | CLI / QQ 管理员 |
| `/search <关键词>` | 检索本地向量库，展示命中通道、余弦相似度与综合分数 | CLI / QQ 管理员 |
| `/history [n]` | 查看最近 `n` 条原始对话流水账（默认 20，上限 500） | CLI / QQ 管理员 |
| `/prompt` | 预览上一轮发给主模型的完整 Prompt 与标签边界（校验静态头部锁死） | CLI / QQ 管理员 |
| `/evict` | 强制切块归档并触发记忆提纯（不看 35k 门槛） | CLI / QQ 管理员 |
| `/snapshot [dry]` | 一致性导出记忆快照并推送私有 Git 仓库；`dry` 仅本地导出不推送 | CLI / QQ 管理员 |
| `/purify` | 手动补齐因离线或故障延迟缓存的待提纯归档 | 仅 CLI |
| `/digest [now]` | 查看当前近况摘要；加 `now` 立即生成一次并返回结果或原因码 | 仅 CLI |
| `/exit` / `/quit` | 优雅退出（QQ 侧仅停止网关进程，协议端继续运行） | CLI / QQ 管理员 |

---

## 架构概览

```text
终端 CLI / QQ 网关（OneBot v11 薄适配器）
  └─▶ TurnCoordinator（防抖 / 连发合批 / 在途抢占 / 挂钩 8 推理闸门与 pending_inbox）
        └─▶ CompanionCore（prepare → generate → commit + 挂钩 1/2/5/9）
              ├─▶ ContextBuilder   静态锁死 <soul>+<user_profile>
              │                    动态区 <recalled_memories> / <glossary> / <recent_sessions>
              │                           / Mod 注入块 / <turn_context> + 时间锚点活跃窗口
              ├─▶ ChatClient       主模型（显式关 Thinking；连续失败/超时自动切 Auto-Fallback）
              ├─▶ sanitize_reply   可选回复清洗 → split_bubbles（||| 拆条）
              └─▶ MemoryPager      ≥35k 软硬对齐切 15k → 提纯分流 event + glossary
                                   失败 defer 落盘，连通后 drain 补齐

AsyncWorker（后台单线程，可选启用）
  ├─▶ 定时补齐 pending 提纯归档（带后台输出红线拦截）
  ├─▶ 连续 6h 无新消息自动生成近况摘要（session_digest）
  ├─▶ 独立 memory/ 仓库定期 git commit
  └─▶ 托管 Mod 定时任务（挂钩 6）

ModHost（app/mod_host.py，默认关闭）
  └─▶ 加载 config/mods/<name>.yaml → mods/<name>/（数据隔离于 modsdata/<name>/）
```

### 目录结构

```text
companion-core/
├── app/
│   ├── core.py                 # 协议无关核心入口 handle_turn / prepare-generate-commit / 回复清洗与拆条
│   ├── session.py              # TurnCoordinator：防抖、合批、抢占、推理闸门与 pending_inbox 水位
│   ├── context_builder.py      # XML 语义边界、Prompt Cache 头部锁死、历史时间锚点与动态区拼装
│   ├── retrieval.py            # 三层漏斗检索（噪音门 / 双通道 + 邻域回捞 + glossary FTS5 / 锚点路由）
│   ├── memory_pager.py         # 35k/15k 软硬对齐换页、双通道提纯入库、defer/drain 离线补齐
│   ├── session_digest.py       # 6h 空闲近况摘要生成与滚动存储（<recent_sessions>）
│   ├── async_worker.py         # 后台单线程代谢调度、后台红线拦截、memory/ Git 自动提交
│   ├── mod_host.py             # Mod 宿主：声明加载、9 挂钩分发、失败隔离、自有存储安全校验
│   ├── llm.py                  # ChatClient 协议 + Gemini / OpenAI 兼容 / Agy CLI / Fake 实现
│   ├── embedder.py             # Embedder 协议 + FastEmbed 本地模型 / Fake 实现
│   ├── store.py                # SQLite Schema（memories + FTS5 虚表 + system_state）与向量检索
│   ├── rawlog.py               # raw_logs.jsonl 只增不改流水账
│   ├── prompts.py              # 提纯指令常量（双通道原子化契约）
│   ├── snapshot.py             # 只读白名单采集、sqlite3 backup 导出、密钥扫描与私有仓库推送
│   ├── commands.py             # 前端无关斜杠命令注册表
│   ├── config.py               # 冻结 dataclass 强校验配置加载器
│   ├── cli_chat.py             # 终端交互外壳与本地调试命令
│   ├── qq_bot.py               # QQ 网关启动入口
│   └── adapters/qq_gateway.py  # OneBot v11 正向 WebSocket 薄适配器
├── config/mods/                # Mod 声明目录（*.example.yaml 入库，本地 *.yaml 忽略）
├── mods/                       # Mod 开发铁律、接口标准与路线图（Mod 代码落于 mods/<name>/）
├── modsdata/                   # Mod 运行态数据（本地忽略、整目录进快照）
├── memory/                     # 独立 Git 仓库：SOUL.md / USER.md / raw_logs.jsonl / session_summaries.jsonl / archive/ / media/
├── data/                       # 本地运行态：episodic.db / snapshot.json / 日志等（被主仓库忽略）
├── deploy/                     # Windows 服务器安装、计划任务、本地覆盖与自检脚本
└── tests/                      # 全离线隔离单元测试套件
```

---

## Mod 扩展机制

v0.2 完成了宿主接口层（`app/mod_host.py`），将非核心玩法能力（作息睡眠状态机、夜间日结、情绪残余、本地环境暗线、主动唤醒、多协议后端扩展等）以旁挂 Mod 形式解耦：

- **9 个宿主挂钩**：① 生命周期、② 动态区注入槽位（严禁进入 `system_instruction`）、③ 只读数据口（返回不可变副本）、④ 自有存储约定（限 `config/mods/` 与 `modsdata/<name>/`，带扩展名 / 20 MB / 密钥扫描）、⑤ 主动出站通道（经协调层投递）、⑥ 单线程调度宿主、⑦ 统一异常隔离、⑧ 推理闸门（拦截时消息照常落盘，放行后自动搭便车不重复写日志）、⑨ 模型后端注册口。
- **默认零侵入**：`mod_host.enabled`、`gate_enabled`、`inject_enabled` 与每个 Mod 的 `enabled` 均默认 `false`；关闭态不加载任何 Mod 代码，主链路输出逐字节不变。
- **规范与规划**：详见 [`mods/README.md`](mods/README.md)、[`mods/MOD_SPEC.md`](mods/MOD_SPEC.md)、[`mods/ROADMAP.md`](mods/ROADMAP.md) 与 [`config/mods/README.md`](config/mods/README.md)。

---

## 测试

全部常规单元测试均在 `tests/conftest.py` 层阻断网络 socket，使用 `FakeClient`、`FakeEmbedder` 与 `tmp_path` 隔离目录，**零网络请求、零真实模型加载、严禁触碰根目录 `memory/` 与 `data/`**：

```bash
.venv/Scripts/python.exe -m pytest -q -m "not integration"
.venv/Scripts/python.exe -m py_compile app/*.py
```

涉及真实 API 或本地 Embedding 权重的端到端测试均标记为 `@pytest.mark.integration`，默认跳过。

---

## 数据主权与安全边界

- **100% 本地化**：对话流水账（`memory/raw_logs.jsonl`）、向量库（`data/episodic.db`）、人设档案（`memory/SOUL.md` / `USER.md`）、近况摘要与 Mod 数据全部存放在本机。
- **双仓库隔离**：主代码仓库 `.gitignore` 严格忽略 `config.yaml`、`memory/`、`data/`、`modsdata/`、`config/mods/*.yaml`、`.env`、`*.db`、`*.jsonl`；`memory/` 作为独立 Git 仓库管理，支持自动 commit 与推送私有仓库备份，随时可回滚。
- **日志只增不改**：`raw_logs.jsonl` 仅允许追加写入，媒体仅存本地路径与元信息，严禁写入 Base64。
- **快照三道安全网**：`/snapshot` 强制执行密钥正则扫描（命中即中止）、扩展名白名单与单文件 20 MB 上限，推送凭据经 `GIT_ASKPASS` 环境变量注入，不进入命令行与日志。

---

## 版本路线图

| 版本 | 定位与核心内容 | 状态 |
| :--- | :--- | :--- |
| **v0.1** | 伪无限上下文底座：`handle_turn`、35k/15k 换页、三层漏斗检索、Prompt Cache 头部锁死、防抖合批与终端 CLI | ✅ 已完成 |
| **v0.1.5** | QQ 网关薄适配器（LLBot OneBot v11）与 Windows 服务器部署方案 | ✅ 已完成 |
| **v0.1.6** | 提纯契约加固、指令注册表与 `/snapshot` 私有仓库一致性快照推送 | ✅ 已完成 |
| **v0.2** | 双通道原子化向量库（`event` + 豁免衰减/FTS5 `glossary`）、6h 空闲近况摘要、`agy` CLI 提纯与离线补齐、回复清洗、后台异步代谢 + 红线拦截 + Auto-Fallback、9 挂钩 Mod 宿主 | ✅ 当前版本 |
| **v0.3** | 多模态输入内核（图片 / 表情包 / 语音原件直读、内核短描述）+ 单代码库双版本能力协商（非多模态模型与 v0.2 逐字节一致）；内核只输出文字，视频/链接代读与媒体/emoji 输出归 Mod | 规划定稿 |
| **v0.4** | 内核侧 Headless Docker + MCP 工具沙箱（按需唤醒、默认关闭）；Mod 侧真实世界信号流与主动唤醒 | 规划定稿 |

---

## 相关文档

- 完整技术栈、检索与换页公式、SQLite Schema、XML 规范与路线图：[`ARCHITECTURE.md`](ARCHITECTURE.md)
- 全量配置模板与字段注释：[`config.example.yaml`](config.example.yaml)
- Windows 服务器部署与运维指南：[`deploy/README.md`](deploy/README.md)
- Mod 接口标准、声明约定与 16 个规划 Mod：[`mods/README.md`](mods/README.md) / [`mods/MOD_SPEC.md`](mods/MOD_SPEC.md) / [`mods/ROADMAP.md`](mods/ROADMAP.md) / [`config/mods/README.md`](config/mods/README.md)

## License

**引擎仓（本仓）自 v0.3.1 起以 [GNU AGPL-3.0](LICENSE) 开源**（2026-12-20 用户拍板，由 MIT 切换；历史版本标签仍为 MIT 授权）。

- 版权：Copyright (c) 2026 Companion-Core contributors。
- 官方独立聊天客户端（Web / PWA + 玻璃盒面板 + 一键安装包）为**闭源免费自用**成品，单独发布于 `companion-core-client`，**不含本仓源码**；本仓 AGPL 授权不影响用户自行部署与二次开发本仓代码的合法权利。
