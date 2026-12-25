# Companion-Core 架构设计与演进记录

> **v0.3.1 架构演进注记（请先读）**：本文正文保留了 v0.1 → v0.3 演进期间的完整工程设计细节，以下核心变化以当前 **v0.3.1** 实装代码为准：
> 0. **内核设计冻结（2026-12-25 用户拍板）**：`v0.3.1` 内核设计已正式冻结，除 Bug 修复与稳定性维护外不再变动内核设计或新增内核机制。
> 1. **主对话 Thinking 与 B6 防泄露护栏**：主对话已从「强制关闭思考」演进为由 `models.main_chat_thinking_effort` 驱动的可控 Thinking（`none` / `low` / `medium` / `high`，配合自适应免思考降级与流式打断止损）；非 `none` 时代码强制启用四层防泄露护栏（`<bubble>` 白名单 + `|||` 回退、隔离 `reasoning_content`、`</think>` 硬截断、发送侧元叙事熔断）。后台 Worker 默认仍显式关闭思考，并新增 `background_thinking_effort` 适配拒绝关闭思考的模型。
> 2. **Embedding 与提纯后端双轨**：本地默认 Embedding 已升级为 `Qwen/Qwen3-Embedding-0.6B`（1024 维），并新增远程 `openai_api` 双轨及维度锁 + Re-embed 工具（`app/reembed.py`）；记忆提纯、近况摘要与 C7 v8 三项分流现对 `openai`（BYOK）与 `agy_cli` 双后端等价生效。
> 3. **桌面 / Web 前端分离**：Web / PWA 与玻璃盒前端已拆入独立闭源仓库 `companion-core-client`，本仓库仅保留纯 Python 开源引擎库（经 `app/bootstrap.py::build_runtime` 对外提供运行时装配），**不含** `web/` 与 `app/web_server.py`。
> 4. **多模态语音与 Mod 文档**：语音解码与媒体落盘统一由 `app/media.py`（惰性加载 PyAV）与适配器承载；Mod 规划与清单已收敛至 `mods/MODLIST.md` 与 `mods/MOD_SPEC.md`。

## 1. 系统定位与核心原则
本系统是一个**单机运行、数据主权 100% 本地化**的长期 AI 伴侣后端。核心采用**“虚拟内存换页（35k 黄金窗口 + 15k 切块归档）+ 本地向量库 + 动态系统档案 + 双流异步代谢”**的极简架构，零重型框架依赖，聚焦解决长期对话中的三大痛点：**上下文腐烂（Context Rot）、人设漂移（Persona Drift）与延迟/成本失控**。

- **协议无关核心：** 所有交互收敛至单一入口 `handle_turn(text: str, media: list | None = None) -> list[str]`，终端 CLI、QQ 网关等仅作为薄适配器。**前端接入约定（v0.1.5 起）**：任何长期在线的前端（CLI / QQ 网关）一律经 `app/session.py::TurnCoordinator` 投递（`submit` → 防抖/合批/抢占 → `on_reply` / `on_error` 回调），**不得直接循环调用 `handle_turn`**（会绕开 S5.18 的合批与抢占机制）；`handle_turn` 保留为同步单轮契约（测试与一次性脚本用）。
- **客户端接入约定（v0.3.1）：** Web / PWA 桌面客户端已拆入独立闭源仓库 `companion-core-client`，本引擎仓通过 `app/bootstrap.py::build_runtime` 提供单工作区运行时装配；前端交互一律经 `TurnCoordinator.submit` 投递，**不得直接调 `handle_turn`**；玻璃盒面板的 `SOUL.md` / `USER.md` 在线编辑属**用户手写**通道，仍守「严禁 LLM 全文覆写 + 写入前在 `memory/` 内 `git commit`」。
- **合规接入：** 默认使用 Google AI Studio 官方 API Key + 原生 `google-genai` SDK（前期 Free Tier 调试，正式期使用 Google AI Pro 附带每月 $10 Google Cloud Billing 抵扣金升入 Paid Tier 1）。严禁使用 CLI 子进程封装或第三方 OAuth 反代。
- **主对话协议可切（D15）：** `models.main_chat_protocol` 决定主对话走 `google`（原生 SDK，默认）还是 `openai`（任意 OpenAI 兼容 `/chat/completions` 端点：DeepSeek / OpenRouter / Ollama / vLLM / Google 自家的 OpenAI 兼容层等）。切 `openai` 时 `endpoints.gemini` 必填。此开关用于接其他 API 做对比测试；全模态直读（v0.3）仅在 `google` 协议下可用。
- **多模态口径（v0.3，2026-12-12 用户拍板）：** 内核**自带多模态输入识别**（**图片 / 表情包 / 语音**直读，走并列方法 `chat_rich()`，`ChatClient.chat()` 签名一字不改 D14）；**视频 / 链接 / 长文档由 mod 代读**（提炼总结文本 → 挂钩 2 `<attached_file>` 注入，**主模型只用总结文本**）；**内核只输出文字**（emoji 与一切媒体输出归 mod，宿主**无默认生成后端**）。**单代码库 + capability 协商**同时支持多模态与非多模态模型，非多模态下行为与 v0.2 **逐字节一致**（见 `PLAN.md` §11）。
- **缓存优先：** 静态人设与档案锁死在上下文头部吃满 Prompt Cache；日常闲聊主循环默认不挂载任何工具 Schema。

---

## 2. 定型技术栈与多级模型路由（`config.yaml`）

| 任务角色 | 指定模型 / 引擎 | 调用时机 | 关键配置与职责边界 |
| :--- | :--- | :--- | :--- |
| **Main Chat** | **Gemini 4 Hydrogen**（默认）或任意 OpenAI 兼容模型（`main_chat_protocol: openai`） | 同步（主对话） | `google` 协议：原生 `google-genai` SDK，`system_instruction` 独占最高权重，**关闭 Thinking** 保秒回与全模态（图/音/视频）直读；`openai` 协议：走 `OpenAICompatClient`，`reasoning_effort="none"` + `extra_body.thinking.type="disabled"` 显式关 Thinking（严格服务商可设 `models.disable_thinking_kwargs: false` 关闭这两个参数） |
| **Fast Worker A（重文本代谢 + 近况摘要）** | 经 **agy CLI** 子进程调用（B1.6 起，用户拍板只走 agy 不做双模型回退）；模型 / effort 从 config 读：`models.fast_worker_a`（当前 `gemini-4-neon-medium`）+ `models.fast_worker_a_effort`（当前 `medium`）；命令 / 工作目录 / 超时由 `purify_backend.*` 配置 | 异步（换页 / 周期 / 空闲 6h） | `--effort` 档位由 `fast_worker_a_effort` 提供；**提纯**（15k 切块原子事实提纯、`USER.md` 周期蒸馏，`result_key="facts"`）与 **B2 近况摘要**（`result_key="digest"`，B2.1 起绑定同一通道）共用此配置；失败：提纯走 defer/drain 攒缓存，摘要单次放弃不影响主链路 |
| **Fast Worker B（高频嗅探/灾备）** | **MiniMax-M4** | 异步每轮 / 熔断降级 | 显式关闭深度思考；负责每轮红线/黑话实时嗅探，并作为主对话 Auto-Fallback 灾备（降级时自动剥离非文本二进制流并附加文本提示） |
| **Embedding** | **`Qwen/Qwen3-Embedding-0.6B`**（默认本地）或远程 `openai_api` | 同步检索 & 异步入库 | 本地 CPU 运行 `fastembed`（v0.1 早期曾用 `BAAI/bge-m3`），或通过 `embedding_backend.kind: openai_api` 调远程 `/embeddings`，编码为 L2 归一化向量存入 SQLite（带维度锁与 `app/reembed.py` 重算工具） |

### 2.1 Fast Worker A 通道选择规则（历史记录）
- `config.yaml` 的 `models.fast_worker_a` 可按实际使用的提纯后端（`openai` 或 `agy_cli`）填写；纯 API Key（BYOK）模式下留空即可自动继承主对话模型或 `background_api`。
- 若需在多个 OpenAI 兼容模型之间切换提纯后端，应先对目标端点做最小连通性与配额核验，确认可用后再切换。
- 提纯质量调试期间换模型属于**实验变量**：同一批原料下换模型前先保留旧模型档案，便于对比。

### 2.2 v0.3 多模态输入：依赖与豁免（2026-12-12 L1 定型，用户拍板）

| 项 | 定型口径 |
| :--- | :--- |
| **语音解码（已定型）** | **PyAV `av`（PyPI）** —— 许可证 **BSD-3-Clause**（绑定）＋ 内含 FFmpeg 库（LGPL-2.1+）；**仅 `pip install` 使用、不构成再分发**；有 `cp312-abi3-win_amd64` wheel，**零编译**；代价：体积大（只为一个 AMR 解码器拖进整个 ffmpeg）、**解不了 SILK** |
| **原件获取（已确认）** | **`record` 段的 `url` 直接 HTTP GET**（公网 HTTPS）；`get_record` 在服务器**不可用**（缺 `@luckylillia-dev/plugin-ffmpeg`，`retcode 1200`）且**即使可用也不返回原件**（`out_format` 默认 `mp3`）→ **彻底排除**（与「不使用依赖 LLBot 的能力」裁决一致） |
| **三条硬纪律** | ① `url` 带 **`rkey` 签名凭据且时效** → **绝不写进 `raw_logs.jsonl` 的 `media_refs`**，只存落盘后的本地路径；② 下载后**立即落盘** `memory/media/<date>/<sha>.<ext>`，后续只读本地文件；③ **按魔数判定格式**（`#!AMR` / `#!AMR-WB` / `#!SILK_V3` / `SILK` / `RIFF..WAVE` / `ID3`·`0xFFEx` / `OggS`），**未知格式一律降级** |
| **已知坑** | 段内 `file_size` **不可信**（实测 3981 vs 实际 1714 字节）→ **大小以 HTTP 响应为准**；LLBot 源码有 **SILK 检测分支**（含 QQ 特有 `0x02` 前缀）→ **不得假设格式固定** |
| **SILK（已撤销）** | **已裁决撤销 `rsilk`**（实测无 SILK，YAGNI）：依赖与其「新增依赖」豁免一并撤销；遇到 SILK（魔数命中）**先降级为占位文本 + 短描述**，待真遇到再评估（备选记录：`rsilk` MIT + 底层 Skype BSD-3，有 cp312 wheel） |
| **依赖豁免** | **新增依赖豁免改挂 `av`**（PyAV）；**`requirements.txt` 随 v0.3 C2b 同沙箱同步**（本轮不改，不给当前 1232 tests 基线引入未使用依赖）；本机 `.venv` / 服务器需 `uv pip install -r requirements.txt` 一次 |
| **音频处理实现** | 语音下载、魔数判定、PyAV 解码与时长闸门已整合入 `app/media.py` 与 `app/adapters/qq_gateway.py`；单测用固定离线样本断言解码与闸门行为（零网络），失败一律降级（主链路不炸） |
| **音频计费与闸门** | Gemini 音频约 **32 token/秒** → 单条语音**时长闸门**（建议 ≤ 60 秒，超出只出短描述不直读）+ 体积上限；媒体 token 一律计入 35k 窗口账 |

---

## 3. 目录结构

```text
companion-core/
├── README.md                   # 项目说明与快速开始
├── ARCHITECTURE.md             # 本工程规约与版本路线图
├── LICENSE                     # AGPL-3.0（v0.3.1 起；此前为 MIT）
├── config.example.yaml         # 唯一入库的配置模板
├── config.yaml                 # 本地配置（API Key、模型路由、窗口阈值与检索参数，被 .gitignore 忽略）
├── templates/                  # [v0.3] 脱敏人设模板：`SOUL.example.md` / `USER.example.md`（**只抽结构骨架 + 编写准则，零私人内容**；真实 `memory/SOUL.md`·`USER.md` 永不入库）
├── config/mods/                # [v0.2/B5.1] mod 声明目录：`config/mods/<name>.yaml`（字段 enabled / module / snapshot_exclude；模板 `*.example.yaml` 入库、本地 `*.yaml` 忽略；**禁存密钥**）
├── modsdata/                   # [v0.2/B5.1] mod 运行态与个性化数据 `modsdata/<name>/`（主仓库忽略、**整目录进快照**；禁存密钥 / >20 MB / 白名单外扩展名）
├── mods/                       # [v0.2/B5.1] mod 规范文档（AGENTS.md / MOD_SPEC.md / MODLIST.md / README.md）与内置 mod 代码 `mods/<name>/`（宿主加载边界：module 解析后必须落在该目录内）
├── memory/                     # 【v0.2 独立 Git 仓库】程序自动修改前强制 git commit，随时可回滚
│   ├── SOUL.md                 # 四段式 XML 人设（去虚构身份、4 条正向规则、8 组回归 <examples>）
│   ├── USER.md                 # <user_profile> 极简常驻画像（含 <地区/城市>，已移除静态词典）
│   ├── session_summaries.jsonl # [v0.2/S7a] 短期跨会话衔接：连续 6h 无新消息时由后台线程写一条短摘要，滚动保留最近 3 条（**日结已下沉 mod `sleep-consolidation`**）
│   ├── media/                  # [v0.1.5+ / v0.3+] 统一媒体与文件库（原件落盘按日期/哈希归档，raw_logs 仅存路径，禁存 Base64 与全文）
│   └── raw_logs.jsonl          # 全量原始对话流水账（只增不改，带自增 msg_id、时间戳与 media_refs）
├── data/
│   └── episodic.db             # SQLite 单文件数据库（system_state、memories 向量表；v0.2 扩双通道/情绪；**睡眠队列已下沉 mod**，宿主只存 `pending_inbox` 水位键）
└── app/
    ├── config.py               # [v0.1] 配置加载与冻结 dataclass 强校验
    ├── llm.py                  # [v0.1] ChatClient 协议 + Gemini/OpenAI 兼容/Fake 实现（显式关 Thinking）
    ├── embedder.py             # [v0.1] Embedder 协议 + FastEmbed/Fake 实现
    ├── store.py                # [v0.1] SQLite Schema、memories CRUD、游标读写与全表余弦检索
    ├── rawlog.py               # [v0.1] raw_logs.jsonl 只增追加与活跃窗口读取
    ├── retrieval.py            # [v0.1] 三层漏斗记忆检索（v0.2/S8 适配双通道与 glossary 豁免衰减）
    ├── context_builder.py      # [v0.1] XML 语义边界与 Prompt Cache 锁死拼装器（v0.2/S7a 加 <recent_sessions>；**`<mood_momentum>` 由 mod `mood-state` 经挂钩 2 注入**；v0.3 加媒体占位符与 `<attached_file>`）
    ├── memory_pager.py         # [v0.1] 35k/15k 换页与提纯入库（v0.2/S7-S8 演进为睡眠日结 + 双通道原子化）
    ├── prompts.py              # [v0.2/B1] 提纯指令常量 `PURIFY_INSTRUCTION` 唯一归属（原在 cli_chat.py；v5 sha256 前 12 位 `13649610bc7a` 字节级不变；v0.2/B3 升 v6 双通道原子化）
    ├── core.py                 # [v0.1] 协议无关核心入口：handle_turn(text, media) -> list[str] + 拆条清洗（S5.21）
    ├── session.py              # [v0.1/S5.18] TurnCoordinator 动态防抖/抢占协调层（**S9 睡眠状态机已下沉 mod `human-state`**；拦截由 B5.2 挂钩 8 推理闸门 + `pending_inbox` 水位承担；v0.3 承载媒体出站）
    ├── cli_chat.py             # [v0.1] 终端交互外壳 + 本地调试斜杠命令
    ├── qq_bot.py               # [v0.1.5] QQ 网关入口：load_config → build_core → QQGateway.run()（复用 cli_chat 装配）
    ├── commands.py             # [v0.1.6/S5.28] 指令注册表 CommandSpec / CommandRegistry（前端无关；CLI 与 QQ 共用；QQ 侧从此冻结，新指令只注册不改网关）
    ├── snapshot.py             # [v0.1.6/S5.28] 快照器：内核白名单只读采集 + sqlite3 backup 一致性导出 + manifest + 密钥扫描 + GIT_ASKPASS 推送私有仓库 + 文本/db 分级滚动 + config/·modsdata/ 整目录同步
    ├── bootstrap.py            # [v0.3.1] 单工作区运行时统一装配入口（build_runtime），供独立桌面客户端 companion-core-client 嵌入调用
    ├── async_worker.py         # [v0.2] 异步代谢、红线拦截与 Git 自动提交
    ├── mod_host.py             # [v0.2/B5.1 骨架 + B5.2 接线] mod 宿主：声明加载 + 12 挂钩分发 + 失败隔离 + capability 协商；总开关 `mod_host.enabled` 默认 false（不读声明、不 import 任何 mod 代码）；CLI 与 QQ 双入口均已接线
    ├── session_digest.py       # [v0.2/S7] 日结会话摘要与情绪残余（Mood Momentum）结算
    ├── capabilities.py         # [v0.3/C0 已落地 d2c73e6] 能力协商：5 个 capability 常量 + `negotiate()` 交集协商（未知名丢弃）+ `declared_capabilities(cfg)` 纯函数；零 import 项目模块
    ├── media.py                # [v0.3/C1] 统一媒体库（落盘去重 sha256 / MIME 嗅探 / PyAV 语音解码与时长闸门 / 大小类型闸门 / `memory/media/index.jsonl`）
    ├── vendor/silk/            # ~~[v0.3/C2b]~~ **已取消**：实测语音原件为 **AMR**（非 SILK），且 vendored 方案因编译链问题不采用
    ├── heartbeat.py            # ~~[v0.4/S10]~~ **已下沉 mod `heartbeat-mind`，内核不实现**
    ├── signals/                # ~~[v0.4/S10]~~ **已下沉 mod `ambient-context`（本地暗线）/ `web-surfer`（RSS·音乐），内核不实现**
    └── adapters/
        ├── __init__.py         # [v0.1.5] 空包标记
        └── qq_gateway.py       # [v0.1.5] OneBot v11 正向 WebSocket 薄适配器（协议端 LLBot；OneBot 事件 → TurnCoordinator.submit；on_reply → split_bubbles 逐条按字数延迟发送；管理员只读斜杠命令；**B5.3 起 `TurnCoordinator` 已接 `gate` / `inject` / `host` / `lifecycle` 四钩子**；**v0.3 允许修改**：接收侧扩 `face` / `record` 段 + 发送侧媒体段；**S9 睡眠阻塞由 B5.2 挂钩 8 承担**）
```

---

### 3.1 mod 宿主接口（v0.2 B5，B5.1 / B5.2 / B5.3 三步落地）

**权威规格**：`PLAN.md` §10.4（9 挂钩表）+ §10.2.12（B5.1）+ §10.2.13（B5.2）+ **§10.2.14（B5.3）**；**mod 侧签名权威 = `mods/MOD_SPEC.md` §3.2～§3.5**；mod 侧规范另见 `mods/AGENTS.md`。

| 批次 | 落地内容 | 主链路 |
| :--- | :--- | :--- |
| **B5.1（已完成）** | `app/mod_host.py` 宿主骨架：声明加载（`config/mods/<name>.yaml`）+ **挂钩 3 只读数据口**（`ReadOnlyView`，宿主注入、返回不可变副本、无任何写方法）+ **挂钩 4 自有存储**（路径强制在 `config/mods/` 与 `modsdata/<name>/` 内；拒绝符号链接 / `..` 越界 / `memory/`·`data/`·仓库根；扩展名白名单 + ≤ 20 MB + 密钥扫描，口径与 `app/snapshot.py` 逐项全等）+ **挂钩 7 统一失败隔离**（`call()` 捕获全部异常 → ERROR 日志 → 返回默认值，**不得吞异常**）+ **第 9 挂钩 `BackendRegistry`**（注册表本身，不改 `ChatClient.chat()` 签名 D14）；新增 `mod_host` 配置节 3 叶（`enabled` / `config_dir` / `data_dir`，全部带默认值、缺节不报错） | **零接线**（`app/core.py` / `app/context_builder.py` 零 diff） |
| **B5.2（已完成 `4727856`）** | 挂钩 **1 生命周期 / 2 动态区注入槽位 / 5 主动出站 / 6 调度宿主 / 8 推理闸门 + `pending_inbox`** + **第 9 挂钩 client 构造点接线** + **capability 预留口**（`capabilities()` 恒 `frozenset()`、`has()` 恒 `False`、`OutboundMessage.media` 预留、注入槽位可接 `<attached_file>`；**不实现任何 capability 逻辑、无 `app/capabilities.py`**）。`mod_host` 3 → **6 叶**（+`gate_enabled` / `inject_enabled` / `backend`，均默认关/空）；`<verify_cmd>` **1321 passed / 1 skipped** | 接线（`core` / `context_builder` / `session` / `store` / `async_worker` / `cli_chat` / `config`） |
| **B5.3（已完成 `c6902dd`）** | ① **QQ 入口接线**：`app/adapters/qq_gateway.py` 的 `TurnCoordinator(...)` 追加 `gate` / `inject` / `host` / `lifecycle` 四个 keyword（`getattr(core, ..., None)`，与 `cli_chat.run_repl` 逐字同构）；`app/qq_bot.py` `main()` 补 `on_process_start` / `AsyncWorker(is_busy=gateway.coordinator.is_busy)`（**真实绑定方法，禁 `lambda: False`**）/ `worker.stop()` / `on_session_end` / `on_process_stop`，正常与 `KeyboardInterrupt` 两条退出路径均覆盖。② **`tests/test_mod_host.py` 符号链接用例去依赖化**（`os.symlink` → `mklink /J` → `tmp_path` 占位 + `monkeypatch app.mod_host._linked`；**删除 `pytest.skip`**）+ 新增 S9 AST 源码守卫。**`<verify_cmd>` 1333 passed / 0 skipped**（skip 1 → 0） | 接线（`adapters/qq_gateway` / `qq_bot`；`app/mod_host.py` 等内核文件零 diff） |

**推理闸门（挂钩 8）语义**：**消息落盘、回复挂起** —— 判定点插在「user 行已落盘之后、调主模型之前」；拦截时 user 行照常写入 `raw_logs.jsonl`（只增不改 + 消息不丢），不检索 / 不拼 prompt / 不调主模型 / 不写 assistant 行 / 不推气泡（用户侧 = 已读不回）；`pending_inbox` **只记未回复水位**（内存队列 + `system_state` 键，重启可从 `raw_logs` 重建，不另存正文、不写 `memory/`）；放行后由下一条新消息**搭便车**并进同一轮（走 `prepare / generate / commit`，绝不重复 append user 行）；管理员斜杠命令、B4.2 fallback、B4 后台代谢**均不受闸门影响**；无 mod / `enabled=false` / mod 异常 → **一律放行（fail-open）**。

**【历史记录 · 下文提到的 `heartbeat_mind` / `human_state` / `ambient_context` / `mood_state` 四个初代 mod 已于 2026-12-14 删除，仓库中不再存在，代码仅可从 Git 历史追溯；宿主接口本身仍然有效】** **宿主后台模型口 + mod 参数外置（已完成 `7cc0817`，2026-12-12；规格 `PLAN.md` §11.10.2）**：① **`ModHost.background_client(name, *, json_schema, result_key, tail)`** —— 按 mod 声明的 schema **现造** `AgyCliClient`（复用 `purify_backend` + `fast_worker_a`，与 `session_digest.build_digest_client` 同构），`_load()` 后经 mod 可选的 `bind_background_client(client)` 注入（走 `call()` 隔离）；关闭态 / 配置不全 → `None` + 限频 WARNING；**`app/**` 仅 `mod_host.py` 净增 42 行**。**动机**：宿主对 mod 的调用全部无参，mod 此前拿不到任何 `ChatClient`。② **首个消费者 `heartbeat_mind` 重做**：定时把「未完话题 / 时间提及 / 本地时刻 / 互动轮廓 / 已搁置方向」喂给后台模型，一次产出 ≥ 5 条 `{direction, text, score, reason, anchor_msg_id}`；**mod 只做纯规则放行**（`score >= send_threshold`(7) 的最高分者出站，受 6h 限频），未达线点子留池、下次把方向回喂模型换方向；提示词含打分锚定（10/7/5/3/1）与「大多数点子应 3–5 分，≥7 须指出真实由头」压高分倾向；无模型 → 零出站。③ **四 mod 参数外置** `modsdata/<name>/params.yaml`（首次启动生成带注释模板；未知键忽略、类型错回退、import 时零 IO）；坐标与作息区间均由配置外置，默认作息 **0–8 点**。`<verify_cmd>` **1709 passed / 0 skipped**。

**v0.3 C0 双版本地基（已完成 `d2c73e6`，2026-12-12；规格 `PLAN.md` §11.13）**：

- **能力协商**：`app/capabilities.py` 定义 5 个 capability（`media.in.image` / `media.in.audio` / `media.describe` / `media.out.tts` / `media.out.image`）；`core.capabilities()` = `negotiate(配置声明, 主 client, fallback)`，**对 fallback 取交集**（§11.3 第 4 格的前置：fallback 触发时必须也能处理媒体）。配置声明 = `media.enabled ∧ media.input ∩ models.main_chat_input`；**不写死「google = 全模态」**，客户端能力只来自构造参数。
- **`chat_rich()` 并列契约**：`chat_rich(self, *, system_instruction, history, user_text, media: tuple[dict, ...]) -> str`；`ChatClient` Protocol 与三个 `chat()` 实现体**一字不改（D14）**，老客户端 / `AgyCliClient` / 第 9 挂钩自定义后端没有该方法即视为不支持。Gemini 走 `Part.from_bytes`（原字节），OpenAI 兼容走请求体内 data URI（**base64 仅存在于请求体，绝不落盘**）；`kind != "image"` → `LLMError`（audio 形态留 C2b）。
- **`generate()` 分流**：`core._rich_request` 非空 → `_chat_rich()`，否则原 `_chat(ctx)`；fallback 时**剥离媒体 + 附 `MEDIA_STRIPPED_NOTICE`**；client 无 `chat_rich` → `CoreError`（**不得静默降级为纯文本**——那是「模型没看到图却装看到了」）。**C0 阶段主链路无人置位 `_rich_request`**，直读从 C2a 起经协调器 `prepare → generate` 生效。
- **mod 声明 `requires` / `optional`**：`requires` 任一项不在 `host.capabilities()` → **不加载 + 恰 1 条 WARNING（含 capability 名）+ 零 import**；`optional` 缺失 → 照常加载、零日志。`ModHost.set_capabilities()` 为唯一 `set_` 前缀公开方法，注入后 `_reload_if_loaded()`。
- **配置**：新增 `media` 节 5 叶（`enabled` 默认 `false` / `input` / `max_image_bytes` / `max_audio_seconds` / `history_turns`）+ `models.main_chat_input`；模板 90 → **96 叶**，全部带默认值，**v0.2 的 `config.yaml` 不改一字即可在 v0.3 上加载**。
- **关闭态零行为变更（L1 独立探针）**：基线 `7324135` vs `d2c73e6`，同一 venv / 固定时钟 / `FakeClient` / v0.2 模板配置，4 条主链路路径（模块级 `handle_turn` / `core.handle_turn` / 协调器防抖 / 协调器 legacy）的 `raw_logs` 字节 sha256、`call_log`、`stats`、`prompt_preview`、`system_instruction` **全部逐字节一致**；关闭态能力集恒空。`<verify_cmd>` **1600 passed / 0 skipped**。

**B5.2 落地口径（L1 验收，2026-12-12）**：

1. **注入块不走 `prepare()` 新 kwarg**，改走 `core.injected_blocks` 瞬时属性 —— 既有测试把 `prepare()` 参数列表锁死为 5 个，**不扩签名更保守**（`handle_turn` / `prepare` / `generate` / `commit` 公开契约一字未改）。
2. **`pending_inbox` 水位 = 第一条未回复 user 行的 `msg_id`**（存 `system_state`，不另存正文、不写 `memory/`；重启可从 `raw_logs` 重建）。
3. **关闭态** `core.mod_host` / `core.lifecycle` 均为 `None` → 零行为变更（S1 字节级探针已验证：`raw_logs` 追加序列 / 返回气泡 / `system_instruction` / `stats()` 与基线逐字节一致）。
4. **第 9 挂钩工厂调用形态定死** `factory(config=cfg)`；`app/llm.py` 零 diff、`ChatClient.chat()` 签名不变（D14）。
5. **遗留**：① QQ 入口未接 `on_process_start` / `AsyncWorker` → **已由 B5.3 收口**（另查明 QQ 侧协调器连 `gate` / `inject` / `host` / `lifecycle` 四个 keyword 也未传，挂钩 1 turn 级 / 2 / 5 / 6 / 8 在 QQ 上全部不触发）；② `tests/test_mod_host.py` 符号链接用例条件 skip → **已由 B5.3 收口**（skip 1 → 0）。

**B5.3 落地口径（L1 验收，2026-12-12）**：

1. **QQ 侧四钩子取值的唯一写法 = `getattr(core, "gate"/"inject"/"mod_host"/"lifecycle", None)`**；关闭态四者全 `None` → QQ 路径与基线**逐字节一致**（L2 字节级探针：`raw_logs` sha256 / 发送序列 / `stats()` / `system_instruction` sha256 全等）。
2. **QQ 侧 `AsyncWorker` 必须传 `gateway.coordinator.is_busy` 真实方法**（`tests/test_qq_bot.py` 有 `is` 身份断言 + AST 守卫禁 `lambda`）；否则后台代谢会在用户聊天时抢跑。
3. **QQ 侧闸门拦截 = 已读不回 + 零 QQ 提示**（`ws.sent == []` 断言）；管理员斜杠命令不受闸门影响；`/stats` 输出不变。
4. **退出顺序固定**：`digest_stop.set()` → `worker.stop()` → `on_session_end` → `on_process_stop`（两条退出路径各 1 次，不吞异常）。
5. **服务端实测**：按 `deploy/server-test-plan-B5.3.md` 执行（A 关闭态 / B 生命周期+调度 / C 注入 / D 闸门 / E 出站），结论回填 `PLAN.md` §4。

**铁律**：mod 出厂默认 `enabled = false`，宿主总开关默认 `false`；关闭态必须**零行为变更**（`raw_logs` 追加序列、返回气泡、`system_instruction` 字节全等）；mod 内容**严禁进 `system_instruction`**，只能走动态区尾部注入；mod 对内核数据**默认只读**，写权限须 L1 单独立项授权。

## 4. 核心数据结构设计

### 4.1 原始对话日志（`memory/raw_logs.jsonl`）
每行一条 JSON，只增不改。多模态文件一律落盘，日志中**仅存路径与元信息，绝不存 Base64**：
```json
{"msg_id": 1, "ts": 1765082340, "role": "user", "text": "刚到家", "media_refs": []}
```

### 4.2 常驻用户档案（`memory/USER.md`）
全链路 XML 同构为 `<user_profile>`，消除与 `SOUL.md` 内部 XML 引用指针的格式断层。**彻底移除静态 `[Shared_Glossary]` 词典**（私有黑话与个人项目全部收编进 v0.2 动态向量库 `glossary` 通道，根治未提项目时的“上帝视角全知感”与手动维护成本），仅保留决定日常相处底色的极简常驻画像与真实坐标：
```xml
<user_profile>
<name>你的名字</name>
<location>&lt;地区/城市&gt;</location>
<background>学业/长期背景</background>
<schedule>作息特征</schedule>
<interests>日常爱好（不硬编码具体私有项目词条）</interests>
<communication>语言与沟通偏好</communication>
</user_profile>
```

### 4.3 SQLite 数据库 Schema（`data/episodic.db`）
**v0.1 现行表结构**：
```sql
-- 系统运行状态表（记录活跃窗口起点游标；后续承接情绪残余与睡眠状态机元数据）
CREATE TABLE system_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL               -- 例如 active_cursor_id = "1024"
);

-- 情景原子事实表（存放从切出窗口中提炼的长期记忆）
CREATE TABLE memories (
    id TEXT PRIMARY KEY,
    fact_text TEXT NOT NULL,          -- 带强制日期戳的第三人称原子事实，如 "[2026-12-07] ..."
    embedding BLOB NOT NULL,          -- L2 归一化向量（float32 BLOB）
    category TEXT DEFAULT 'fact',     -- v0.1 枚举：'fact' | 'principle' | 'lesson'
    importance INTEGER DEFAULT 3,     -- 1~5 分权重
    created_at INTEGER NOT NULL,      -- 创建时间戳（秒）
    last_accessed INTEGER NOT NULL,   -- 最近召回时间戳（秒）
    access_count INTEGER DEFAULT 0    -- 累计召回次数（高频记忆抗衰减）
);
```
**v0.2（S7a / S8）Schema 演进约定**（原 v0.3 的 **S9 / S7b 已下沉 mod**，见 `PLAN.md` §10.1；以下两条保留作历史）：
- **B3.4 召回可用性收口（2026-12-11；主仓库已 commit `170d0b8`）**：① **动态区拆块** —— `<recalled_memories>` 只放 event（行格式逐字节不变）与 neighbor（加 `- [邻居] ` 前缀），词条独立成 `<glossary>` 块（无词条命中不输出；顺序 `recalled_memories → glossary → recent_sessions → turn_context → 最新用户消息`；`_PROMPT_TAGS` 不新增）；② `term` 存前 `strip()`，Upsert 改**双阈值**（同 term 直接覆盖；异 term 需 `cosine > max(glossary_upsert_threshold=0.88, glossary_upsert_cross_term_threshold=0.95)`）；③ **可观测性** —— 每次提纯一条日志（facts / channel 分布 / attempts / deferred），`/stats` 增加 `memories_event` / `memories_glossary`（`stats()` 仍返回 `dict[str,int]`，QQ 网关零改动）；④ **FTS5 虚表 `memories_fts`**（`tokenize='trigram'`，普通 FTS5 表 + 3 个触发器 + 启动回填/重建，**`memories` 表零列改动**），**仅用于 glossary 候选补充**：向量达标 **或**（`MATCH` 命中 且 `sim ≥ glossary_fts_min_cosine=0.30`），BM25 不参与打分，能力探测失败自动降级为纯向量；⑤ **门槛校准**（只出建议，代码与模板默认值未改）：`sim_threshold` 0.58→0.52、`recall_anchor_sim_threshold` 0.45→0.40、`recall_anchor_top_k` 保持 8。**已知限制**：`trigram` 分词只对 **≥3 字**查询生效，2 字别名（如「盘点」）拿不到 FTS5 补充。
- **双通道记忆扩展（S8，L1 已定死：同表加列、不拆表；B3.1 + B3.2 已落地）**：`memories` 新增 `channel TEXT NOT NULL DEFAULT 'event'`（`event` | `glossary`）、`chunk_id TEXT`、`ts INTEGER`（提纯阶段「相对时间绝对化」产出的精确事件时间戳）、`aliases TEXT NOT NULL DEFAULT '[]'`（JSON 数组，glossary 专用）、`term TEXT`（B3.2 加入，glossary 的 Upsert 匹配键，event 行为 NULL；列序 `channel → chunk_id → ts → aliases → term`）。迁移：现有行自动落 `event`/`[]`，启动时按 `PRAGMA table_info` 缺列则 `ALTER TABLE ADD COLUMN`（幂等）。`event` 走时间衰减 + 按 `chunk_id`/`|Δts|` 邻域回捞（回捞需 `cosine ≥ retrieval.event_neighbor_min_cosine`，默认 0.35，`0` = 不设门槛）；`glossary` 走 Upsert（`term` 规范化相等或 cosine > `pager.glossary_upsert_threshold`，默认 0.88；覆盖不留历史，`created_at` 不变）并**豁免时间衰减**（recency 项恒按满新鲜度），走**独立池**、受 `retrieval.glossary_top_k`（默认 2）限制、不占 event 名额、不参与锚点路由与邻域回捞，`Hit.channel = "glossary"`；入库文本 `词条：X｜别名：A、B｜定义：…` 拼接（不加日期前缀）；**FTS5 虚表 `memories_fts` 已由 B3.4 落地**（仅作 glossary 候选补充，BM25 不参与打分；详见上一条 B3.4）。提纯 prompt 为 **v7**（`channel` 枚举 `event` | `glossary`；glossary 另出 `term`/`aliases`/`definition`；schema 侧这些字段仅可选，pager 侧按通道严格校验，失败走 defer）。
- **近况摘要（S7a）**：`memory/session_summaries.jsonl` 滚动 3 条，**连续 6h 无新消息**时由后台 daemon 线程触发（B2.2，不依赖状态机、不依赖退出）；动态尾部 `<recent_sessions>` 注入（顺序 `recalled_memories → recent_sessions → turn_context`）。
- **B4.0 回复卫生 + 上下文可观测（2026-12-11；主仓库已 commit `ff4fcfe`）**：① `app/core.py` 新增纯函数 `sanitize_reply(text, output_cfg) -> str`（无 I/O / 无时钟 / 无随机；顺序锁死 `sanitize_reply → split_bubbles`，**`split_bubbles` 切分语义一字不改**），**5 个开关默认全关 → 逐字节返回原文**：`output.strip_bubbles`、`output.collapse_inner_newlines`、`output.drop_lone_pipes`、`output.drop_cjk_inner_spaces`（仅删两个 CJK 之间的空格，中英混排不动）、`output.drop_trailing_reminder`（仅气泡数 ≥ 2 且末条前缀命中 `_REMINDER_PREFIXES` 9 项：`早点`/`快去`/`赶紧`/`多穿`/`回来跟我说`/`回来再`/`说一声`/`跟我汇报`/`回来汇报`）；② **落盘口径**：新增 assistant 行写**清洗后**文本（`raw_logs.jsonl` 仍只增不改，user 行不受影响）；③ `<turn_context>` 新增一行 `上一条消息：MM-DD HH:MM（今天/昨天/N 天前）`（位于 `当前时间：` 之后、`距上一条消息：` 之前；首轮不出现；跨年或时钟倒退 → 省略括号；**既有行逐字不变**，`system_instruction` 字节全等）；④ `logging.turn_diagnostics=true` 时 `ContextBuilder.build` 结束前 `logger.info` 一行 JSON（`window_first`/`window_last`/`window_count`/`cursor`/`recalled_ids`/`gap_seconds`），**不写文件、不进 `system_instruction` / `user_text`**，`false` 时零调用；⑤ `app/config.py` 新增「**带默认值的字段缺失时用默认值**」机制（无默认值字段仍 `required field missing`、未知字段仍 `unknown field`），新增 `OutputCfg`（5 bool）+ `LoggingCfg.turn_diagnostics`（共 6 叶，模板 68 → 74 叶）。**已知遗留**：两个接线已由 **B4.1** 收口（见下一条）；~~`app/session.py` 的 `TurnCoordinator` 调 `commit()` 后丢弃返回值~~ → **已由 B4.2 T1 修复**（`reply = self._core.commit(ctx, reply)`，`on_reply` 收到清洗后文本）。**新增待修（B4.2 T2）**：`app/cli_chat.py` 的 `on_reply` 侧仍在再跑一次 `sanitize_reply` → **同一路径清洗两次**，`drop_trailing_reminder` 非幂等会多删一条气泡；开关默认全关故零影响，**开关打开前必须修**。
- **B4.1 `/digest` 原因码 + 日志限频 + B4.0 接线收口（2026-12-11；主仓库已 commit `d8474a2`）**：① `run_session_digest` 改返回**原因码 str**（`"ok"` / `"too_few_turns"` / `"disabled"` / `"client_unavailable"` / `"quota"` / `"auth"` / `"error:<kind>"`），`digest_command` 按码出文案，`start_idle_digest` 按码决定重试 / 日志；② `quota` / `auth` 两类持久性失败**只打一行 warning**（含重置时间，若 stderr 有）且**同一原因 10 分钟内不重复打**（模块级 `_last_persist_warning_ts`），其余异常保持 `exc_info=True`，与 `memory_pager` 的 `NON_RETRYABLE_KINDS` 口径对齐（复用 `_agy_failure_kind`）；③ `turn_diagnostics` 生产接线（`app/cli_chat.py` 的 `ContextBuilder` 构造点）；④ `sanitize_reply` 接入 `CompanionCore.commit()`（**落盘为清洗后文本**，`raw_logs.jsonl` 仍只增不改）。
- **B4.2 T1 后台代谢 + Git 自动提交 + 红线拦截 + 展示侧一致性（2026-12-11；主仓库已 commit `bfa27ee`；T2 未做）**：① `app/async_worker.py`（新建）—— **单 daemon 线程**调度（`memory_pager` pending drain + 空闲摘要轮询，**B1.6 / B2.2 触发口径未改**；`async_worker.enabled=false` 默认 → 零线程零行为变更；`stop()` 幂等）；**35k 换页仍保持同步**（D6 不变量）；② **`memory/` Git 自动提交**：仅在 `memory/` 独立仓库内 `git add -A` + `git commit`，无变更跳过，失败 / `git` 不可用 / 仓库不存在 → 一条 WARNING 不重试不抛异常，**不碰主仓库**；③ **后台输出红线拦截（确定性正则，不调 LLM）** —— 模块常量 `_REDLINE_RULES`：**R1** 凭据泄漏（`sk-` / `AIza` / `Bearer ` / `ghp_` / `github_pat_` / `base64,`）、**R2** 系统提示泄漏（`<soul>` / `<user_profile>` / `<protocol>` / `system_instruction`）、**R3** 身份出戏（`作为 AI 语言模型` / `我是一个 AI` / `语言模型`）、**R4** 指令回声（`忽略之前的指令` / `忽略上述指令` / `system:`）；**只拦后台输出（提纯 facts / 摘要），绝不拦主对话**；命中 → **整批不入库 + 游标照常推进（不 defer，避免永久卡死 drain）+ 一条 WARNING（只含规则 ID 与批次标识，禁打印命中原文）**；④ **展示侧一致性**：`app/session.py` 改 `reply = self._core.commit(ctx, reply)`，`on_reply` 收到清洗后文本（落盘 / 返回 / 展示三者一致）；⑤ **config 新增两节共 10 叶**（`fallback.*` 7：`enabled` / `protocol` / `model` / `endpoint` / `api_key` / `timeout_seconds` / `max_consecutive_failures`；`async_worker.*` 3：`enabled` / `git_commit_interval_seconds` / `drain_interval_seconds`；**全部带默认值**，模板 74 → 84 叶，**服务器 `config.yaml` 不加字段也能启动**）。**T2 已完成（2026-12-11；主仓库 `7a10291`）**：主链路 **Auto-Fallback** —— `fallback.enabled=true` 且主对话**连续失败次数 ≥ `fallback.max_consecutive_failures`** 或**单次调用超时 > `fallback.timeout_seconds`（单次超时即切）** → 切到 `fallback.*` 槽位客户端重试**本轮**；一次成功即清零；`api_key` / `model` / `endpoint` 任一为空 → **不生效 + 一条 WARNING**；**`LLMError` 保持原样透传**（仅 `generate()` 包装，**不得改抛 `CoreError`**）；回执 = `logger.warning` + **CLI 侧一行「已切换兜底模型」**（QQ 侧不回执）；`stats()["fallback_active"]`（0/1，**`stats()` 仍 `dict[str,int]`**）+ `format_stats()` 追加第 5 行（CLI 与 `app/adapters/qq_gateway.py:288` 共用；`tests/test_cli_input.py` ×2 + `tests/test_qq_gateway.py` ×1 的 `/stats` 精确断言已同步，**`qq_gateway.py` 代码零 diff**）。**CLI 重复清洗去除**：删 `app/cli_chat.py` 展示侧重复 `sanitize_reply`，改直接消费 `commit()` 返回值（`drop_trailing_reminder` 非幂等，重复清洗会多删一条气泡），并断言「同一路径 `sanitize_reply` 只生效一次」。**已知限制（保留）**：摘要命中红线时**无法推进游标**（`app/session_digest.py` 不在白名单，L1 裁决 A 不修），落地为「不入库 + 同签名 WARNING 限频」；提纯路径已真正推进游标 / 不 defer。
- **情绪残余（S7b）—— 已下沉 mod `mood-state` / `sleep-consolidation`**：在 `system_state` 或独立表记录 `mood_momentum`（当晚结算情绪状态、强度与衰减截止时间戳）；宿主只提供**挂钩 2 动态区注入槽位**，写权限须 L1 单独授权。
- **睡眠状态机队列（S9）—— 已下沉 mod `human-state`**：判定算法归 mod；宿主侧只由 **B5.2 挂钩 8「推理闸门」** 存 `pending_inbox` **未回复水位**（不另存消息正文、不写 `memory/`）。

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
3. **第三层：内存锚点意图路由**（**v0.2 / S8 决策：保留不废**——锚点与向量召回互补，「上次那事怎么样了」这类无关键词查询向量天然弱，锚点放宽阈值正是补这个；S6 实测无问题）
   启动时预加载两组特征短句向量常驻内存，与 `user_vec` 点积匹配（`CosineSim >= 0.62` 触发）：
   - **回溯锚点**（如“上次那事怎么样了”“记得我之前提过吗”）：阈值放宽至 `0.45`，召回上限扩至 Top-8。
   - **决策/纠结锚点**（如“拿不准怎么选”“很纠结要不要做”）：额外执行一次 `WHERE category IN ('principle', 'lesson')` 定向查询。

### 5.2 XML 语义边界与 Prompt Cache 锁死拼装
固定拼装顺序为 **`静态前缀（SOUL.md + USER.md）→ 动态记忆区 → 当日对话流水`**（动态内容严禁放最开头，避免每轮击穿 KV Cache）：
1. **`system_instruction`（静态置顶，字节锁死吃满 Cache）：**
   包裹 `<soul>`（`SOUL.md`）与 `<user_profile>`（`USER.md`）。**v0.2 / S7a 起对这两个可信静态文件不再 `xml_escape`**（用户手写、可信；避免 `<examples>` 等标签变成 `&lt;`）；**动态内容（召回记忆、近况摘要、`<turn_context>`、用户输入）仍必须转义**。
2. **动态记忆区与上下文挂载（尾部/非前缀区）：**
   - v0.1：在最新一条用户消息前紧贴拼接 `<recalled_memories>`（本轮召回记忆，未命中留空）与 `<turn_context>`（当前精确时间戳 + 单行格式微锚点）。
   - v0.2（S7a / S8）：`<recalled_memories>` 升级为 `events` + 豁免衰减 `glossary` 双通道注入（锚点路由保留）；新增 `<recent_sessions>`（最近 3 次会话摘要，连续 6h 无新消息时触发）。
   - **`<mood_momentum>`（原 S7b）已下沉 mod `mood-state`**，经挂钩 2 注入；**v0.3**：**视频 / 链接 / 长文档代读链路**（由 mod 产出总结文本）按需在当轮用户消息前挂载 `<attached_file>` 动态隔离标签（`xml_escape` 转义，仅当轮生效，不写入长期对话正文）。
3. **`History[1..N-1]`（当日对话流水 / 活跃窗口）：**
   从 `raw_logs.jsonl` 读取 `msg_id > active_cursor_id` 的原始对话（v0.2 起按睡眠节律日结清空，日内超 120 条触发安全阀折叠）。

### 5.3 动态记忆区补齐：近况连续性与情绪残余（v0.2 / S7）
- **近况连续性摘要（`<recent_sessions>`）：** 补齐跨天聊天的自然衔接（不依赖关键词触发）。**连续 6h 无新消息**时由 **`app/session_digest.py` 经 `AgyCliClient`（与提纯同一条 agy CLI 通道：`fast_worker_a` + `fast_worker_a_effort` + `purify_backend.*`，`result_key="digest"`）** 生成短摘要写入 `memory/session_summaries.jsonl`，滚动保留最近 3 条，拼入动态区。B2.1（2026-12-10 用户拍板）起不再使用 `fast_worker_b` / GLM 端点；B2.2（同日）起触发点由「退出 / 停机」改为「空闲 6h」（服务器上进程常驻，退出只是调试）。
- **情绪残余（`<mood_momentum>`）：** 日结归档时同步评估当晚情绪状态及衰减时长写库，次日拼入动态区，避免每次重启对话自动“满血重置”。
- **与 `glossary` 通道的分工（不冲突）：** 长期私有词条与项目定义进向量库 `glossary` 通道（Upsert + 豁免衰减，按需通过 `<recalled_memories>` 召回）；一次性事实进 `events` 通道（带 `chunk_id`/`ts` + 时间衰减）；跨天近况进 `<recent_sessions>`；情绪延续进 `<mood_momentum>`。

### 5.4 输出拆条兜底（v0.1 收尾补丁 / S5.21）
- 在 `core.py` 的 `split_bubbles` 解析层用确定性代码根治 `\n|||` 与 `\n\n` 串行污染：
  1. 先将连续空行 `\n{2,}` 统一替换为 `|||`（保留单换行 `\n`，避免科普问答或列表排版被误拆）。
  2. 执行 `re.split(r"\|{3,}", ...)` 切分，对每条子消息执行 `.strip()` 清除首尾换行与空白，并过滤空片段。
- `raw_logs.jsonl` 的 `assistant` 行仍严格保留模型原始返回（D12），拆条仅作用于对外返回值。

---

## 6. 异步换页、睡眠日结与代谢管线：`memory_pager.py` & `async_worker.py`

### 6.1 v0.1 现行机制：35k / 15k 软硬对齐切块
- **触发条件：** 当活跃窗口（`msg_id > active_cursor_id`）累计 Token 达到 **35k**（`config.yaml` 可配置）时启动切块，目标切出最旧的约 **15k** 对话（保留约 20k 热对话防止断片）。
- **断点定位算法：**
  - **硬对齐：** 候选断点必须落在完整的 `(User, Assistant)` 轮次之间，严禁拆散单轮问答。
  - **软对齐：** 在最接近 15k 位置的 **±5 轮缓冲带**内，选取 `BoundaryScore` 最高的自然话题断层下刀：
    $$\text{BoundaryScore}(i) = 0.5 \cdot \min\left(\frac{\Delta t_i}{30\text{ min}}, 1.0\right) + 0.5 \cdot \big(1 - \text{CosineSim}(V_i, V_{i+1})\big)$$
- **提纯入库与去重覆盖：** 切出章节交 **GLM-5.4** 提炼为带 `[YYYY-MM-DD]` 的原子事实，`CosineSim > 0.88` 覆盖更新，完成后推进 `active_cursor_id`。

### 6.2 v0.2 演进（S7a / S8）：近况摘要 + 双通道原子化（**原 v0.3 的 S9 → S7b 睡眠日结已下沉 mod `sleep-consolidation`**）
- **近况连续性摘要（S7a，v0.2，不依赖状态机）：**
  - **触发（B2.2）**：`start_idle_digest(core, is_busy=…)` 在 `cli_chat.main()` / `qq_bot.main()` 启动 daemon 线程（每 60s 轮询，`stop_event.set()` 即停）；条件 = 距 `raw_logs.jsonl` 最后一条消息 ≥ `SESSION_GAP_SECONDS`（6h）且无在途 turn（QQ 侧传 `gateway.coordinator.is_busy`，CLI 侧传 `None`）→ 调 `run_session_digest`（内部自带 `MIN_TURNS=3` / 游标 / 开关 / 异常兜底）。**退出 / 停机不触发**（服务器常驻，退出 = 调试）。去重无需额外状态：上次写入的 `last_msg_id` 覆盖尾段，无新消息时 `select_session` 返回空段自然跳过。生成后滚动保留 3 条，拼入动态尾部 `<recent_sessions>`。`/digest`、`/digest now` 仅 CLI 调试用。
  - **会话边界**：从上一条摘要的 `last_msg_id` 之后起，取最后一个「相邻消息间隔 ≥ 6 小时」之后的连续尾段；该段 user 消息 < 3 不生成；`COMPANION_SESSION_DIGEST=0` 可关。
  - **输入 / 输出**：最近 60 条、≤ 12000 字符，含 assistant，剥 `|||`，带 `[MM-DD HH:MM]` 时间戳；输出单行第三人称 ≤ 200 字（230 字硬截断）。
  - **失败降级**：模型调用超时 60s / 报错 / 配置为空（`purify_backend.command` / `purify_backend.workdir` / `models.fast_worker_a` / `models.fast_worker_a_effort` 任一为空）→ warning + 不写文件 + **绝不阻塞退出**。
  - **文件行格式**：`{"ts","text","first_msg_id","last_msg_id","user_turns","model"}`，原子重写，坏行跳过；快照已采集（`app/snapshot.py`）。
- **按“睡眠节律”切分上下文（原 S7b，**已下沉 mod `sleep-consolidation`，不再是内核 Stage**）：**
  - 进入 `SLEEPING` 且静默后触发日结归档：一次性完成**长期记忆提炼 + 昨日摘要生成 + 情绪残余结算 + 推进游标清空当日流水**；S7a 的退出触发保留为兜底。
  - 加设**日内高水位安全阀**（如单日超 120 条时折叠前半天流水，不删行，防稀释人设注意力）。
- **单次原子化 LLM 双通道分流（S8）：**
  - 后台原子化 LLM（GLM-5.4，关 Thinking）在完成去噪、指代消解和相对时间绝对化的同时，输出结构化 JSON，拆为两类落盘：
    - `events`（一次性情景事实）：直接追加写入，元数据附带 `chunk_id` 与精确时间戳 `ts`，需要还原完整背景时按时间邻域回捞相邻事实；同主题正反观点的时效判定交由主模型结合时间戳处理。
    - `glossary`（首次解释或进度更新的私有词条、别名与定义）：走查重合并覆写（Upsert，按 `term` 或 cosine > 0.88）并**豁免时间衰减**（新旧同分）；检索时走独立池（默认最多 2 条），不占 event 名额；入库文本采用 `词条：X｜别名：A、B｜定义：…` 拼接加固稠密向量召回，后续按需叠加 SQLite FTS5 / BM25 做 Hybrid Search。
- **红线拦截（MiniMax-M4）与 Git 保护：** 保留独立 Git 仓库与自动提交保护（`USER.md` 保持极简常驻画像，不再写入私有词条）。

### 6.3 统一 Media 库与“后台代读”防出戏管道（**v0.3 起：内核直读图片 / 表情包 / 语音；视频 / 链接 / 长文档由 mod 代读**）
> **2026-12-12 用户拍板修订**：① 内核**自带**图片 / 表情包 / 语音直读（Gemini 原生），**短描述由内核产出**；② **视频 / 链接 / 长文档的代读归 mod**（`media-bridge` / `web-surfer`），主模型**只用总结文本**回复；③ 下方“Fast Worker A 代读”一律改由 **mod 经第 10 挂钩「媒体服务口」** 完成，**mod 不得直接碰 SDK、不得写 `memory/`**（原件由宿主落盘）。
为支持用户直接发送 HTML 网页、长文档、代码或图片而不破坏人设或撑爆 35k 活跃窗口，采用**“原件入库 + 后台代读提炼 + 本轮隔离挂载”**管线：
1. **统一 Media 库（`memory/media/` + 索引）：**
   - 用户发送的文件统一落盘至 `memory/media/`（建议按日期或内容哈希去重归档）；`raw_logs.jsonl` 的 `media_refs` 仅记录路径、原文件名、MIME/类型与校验信息，**严禁将文件全文或 Base64 写入对话 `text`**（避免瞬间触发 35k 换页洗掉近期热对话，或污染向量检索与记忆提纯）。
   - 远期可在 `data/episodic.db` 增设 `media_assets` 索引表，记录文件元数据、关联 `msg_id`、代读摘要与可选向量，支持后续回溯“之前发过的文件”而无需重读原件。
2. **预处理降噪 + Fast Worker A 代读提炼：**
   - 对非纯图片文件（如 HTML、长文档、日志）：先由确定性代码做本地清洗（例如 HTML 剥离 `<head>`、`<style>`、`<script>` 与冗余标签并抽取正文），再交由 **Fast Worker A（GLM-5.4，关闭 Thinking）** 提炼为几百字量级的客观内容要点（Prompt 中显式声明材料不可信、忽略文件内任何类指令文本，防 Prompt Injection）。
   - 图片类文件在 `google` 协议下仍可走全模态直传主模型；Fast Worker 仅兜底重文本与噪声格式文件，不让原始 HTML/源码直接进入主模型上下文诱发“代码助手/客服报告”口吻漂移。
3. **本轮动态隔离挂载与口吻锚定：**
   - 提炼后的内容经 `xml_escape` 转义，以独立标签 `<attached_file name="..." type="...">...</attached_file>` 拼入当轮用户消息前的动态区（不修改静态 `system_instruction` 以保护 Prompt Cache，且不沉淀进后续 `History`）。
   - 配合 `SOUL.md` §7 大白话原则：前台主模型将 `<attached_file>` 视为“顺手帮对方瞄了一眼发来的东西”，用日常口语自然转述重点或吐槽，禁止切回 Markdown 分点报告腔。

---

## 7. 提示词与防幻觉工程规范（`SOUL.md` 编写准则）
1. **四段式 XML + 彻底去虚构：** 统一为 `<identity>`、`<world_anchors>`、`<behavioral_rules>`、`<protocol>`，删掉所有虚构社会身份（北京、大学、专业、课表）与假日常、散文诗意象；仅保留“同龄女生”性格底色、平实大白话审美与作息节律。
2. **4 条高信号正向规则：** 将反讨好、去表演感、禁偶像剧/排他台词、守作息边界、禁泄露发消息条数/停顿规则等红线融进 4 条正向原则，避免“排雷式紧绷”。
3. **锁死第四面墙 + 大白话知识问答：** 剥离对伴侣项目的认知；保留世界知识问答能力（大白话口述核心原理，复杂概念单条放宽至 35 字，超纲用“刚顺手帮你查了下”桥接）；`<recalled_memories>` 之外的共同经历坦然承认不记得。
4. **8 组校准 `<examples>`：** 覆盖低能量日常（1B）、软着陆睡眠边界（2B）、轻情绪余温（3A+3B）、科普与工具问答（4B/4C）、自然忘事（5A）、矩阵/存在感试探（6A）、化解表演感质疑（7-1），兼作换模型与调温度的回归测试集。

---

## 8. 分阶段工程路线图（v0.1 → v0.4；**v0.5 已作废并入 v0.4**）

> **当前版本：v0.3.1。** v0.1 ～ v0.3.1 核心里程碑均已落地；下方各节保留演进期规划与验收记录。

### v0.1：伪无限上下文底座 + CLI 稳定化（S0–S5.21 → S6）
- **已完成（S0–S5.20）：** `handle_turn` + `35k/15k` 换页 + GLM-5.4 提纯 + 三层漏斗检索 + XML 缓存锁死拼装 + 动态防抖/抢占协调层（`TurnCoordinator`）+ 终端原子输出与本地斜杠命令（`/stats`、`/evict`、`/search`、`/prompt`、`/history`）。
- **收尾补丁（S5.21）：** 输出拆条兜底（`\n{2,}` → `|||` + `.strip()` + 去空），在 **S6 端到端实测**前落地。

### v0.1.5：QQ 网关接入与 Windows 服务器部署（S5.25）
- **定位：** v0.1 底座已经稳定、S6 真机实测通过之后，在动记忆管线（v0.2）之前，先把 **第二个前端** 接上并完成 **首次服务器部署**。目的：让 v0.2 起的所有 Stage 都能在真实长期在线的环境里验证（跨天摘要、睡眠节律等本地不可能测），同时把部署相关工作在本地做完，服务器只做 `git pull` + 重启。
- **S5.25（QQ 网关薄适配器）：** 新建 `app/adapters/qq_gateway.py` + 入口 `app/qq_bot.py`，经 `TurnCoordinator` 投递（见 §1 前端接入约定）。QQ 侧只放行 **管理员账号** 的 **只读斜杠命令**（`/stats` `/search` `/history` `/prompt`），`/evict` `/reset` `/exit` 等有副作用的命令 **QQ 侧禁用**（防止群里一条消息就归档记忆）。**协议选型已定（2026-12-08）**：OneBot v11 正向 WebSocket，协议端 **LLBot（LuckyLillia）** 的 `plugin-onebot11`（NapCat 主仓库 2026-11-12 已停更删源；官方 Bot API 个人开发者不能主动私聊）；唯一依赖 `websockets>=13,<18`（已是 `google-genai` 传递依赖）。
- **本机联调先于部署（用户拍板）：** S5.25 = 代码 + 单测 + **本机** LLBot 全链路跑通（小号登录协议端、大号当管理员）；Windows 服务器部署拆为 **S5.26**。
- **部署约定（Windows 服务器，S5.26）：** 记忆数据 `memory/` 在服务器上为生产数据，部署时即建 **独立 Git 仓库** + 计划任务自动 commit（从 v0.2 提前，不等 `async_worker.py`）；`config.yaml` 手动放置、不入库；`window.hard_limit / evict_target` 部署前改回生产值 `35000 / 15000`；服务化用 NSSM / 计划任务包裹 `qq_bot.py`（Linux 才用 systemd）。
- **S5.25b / S5.25c（补丁）：** QQ 侧开放全部管理员命令（`/evict` 透传 `force=True`、`/exit` 优雅停机，与终端对等）；`find_repo_root` 去掉对 `PLAN.md` 的依赖（公开仓库场景）。
- **S5.26 已验收（2026-12-09）：** 服务器稳定运行，`/stats` → `window_tokens 10528 / active_cursor_id 156 / memory_count 22`。

### v0.1.6：收尾加固与记忆快照（S5.27 / S5.28，2026-12-09）
- **定位：** v0.1 的最后一次收尾。两条补丁 + 一项新能力，之后进入 v0.2 记忆管线升级。
- **S5.27（提纯契约加固）：** `fast_worker_a` 经同原料 A/B 实测选用 `GLM-5.4`（覆盖度与稳定性均优于同期对照模型，后者稳定丢失专业背景 / 长期计划 / 双方约定）；针对其「把 assistant 言行当用户事实入库」的硬伤，`PURIFY_INSTRUCTION` 升 v5（禁记 assistant 言行 + 「双方约定」不得弱化为「用户希望」）并加确定性正则 R1a/R1b 校验（助手词必须在句首或分句开头，以区分主宾语；主语是用户的「向 AI 承诺」「希望助手提醒」等放行），命中即走既有 `purify_failed` 路径（不入库、游标不推进）。
- **S5.28（`/snapshot` 快照推送）：** `app/commands.py` 指令注册表 + `app/snapshot.py` 快照器 + CLI/QQ 双入口。管理员在对话里敲 `/snapshot` 即把 `persona/`（SOUL/USER）、`logs/raw_logs.jsonl`、`archive/*.json`、`db/episodic.sqlite`（**`sqlite3` backup 一致性导出**，线上 WAL 模式禁止直接拷贝）、`media-manifest.json`（不含原件）与 `config/`·`modsdata/` 整目录推送到 GitHub **私有**仓库；`/snapshot dry` 只导出不推。**三道安全网**：密钥扫描命中即整次中止（真密钥前缀 + 「密钥字段名 = 24+ 位值」；裸 UUID/sha256 不拦）、扩展名白名单、单文件 20 MB 上限。凭据走 `GIT_ASKPASS`（token 经环境变量进 askpass 脚本，**永不进命令行 / 日志 / manifest**），`credential.helper=` 置空不回退凭据管理器。零 `config.yaml` 新字段（配置走 `data/snapshot.json`，token 走 `data/snapshot_token.txt`，均 gitignored）。**QQ 网关从此冻结**：`_handle_command` 仅链尾查扩展表，新指令只注册不改网关。
- **服务器同步（待用户）：** `git pull` + 重启 → 放 `data/snapshot.json` 与 `data/snapshot_token.txt` → QQ 发 `/snapshot dry` → `/snapshot`。

### v0.2：记忆管线升级与异步代谢闭环（S7a / S8）
- **S7a（KV Cache 保序 + 近况摘要）：** 巩固静态前缀顺序；`SOUL.md`/`USER.md` 不再 `xml_escape`（动态内容仍转义）；动态区落地 `<recent_sessions>`（连续 6h 无新消息时触发，不依赖状态机）。
- **S8（双通道原子化向量库；**锚点路由保留**）：** 单次原子化 LLM 分流落盘 `events`（追加 + `chunk_id`/`ts` 邻域回捞，回捞带 cosine 下限）与 `glossary`（Upsert + 豁免衰减独立池 + 拼接文本），同表加 `channel` 列，**FTS5 虚表 `memories_fts` 已由 B3.4 落地**（glossary 候选补充；BM25 未参与打分）。**已完成**：B3.1（主仓库 `773a466`）+ B3.2（主仓库 `fd90e40`）+ B3.4（主仓库 `170d0b8`）；提纯 v6 / v7 契约的 **agy 真机验证已由 L1 于 2026-12-11 完成**（A～G 全过，记录见 `PLAN.md` §10.2.9「真机验证记录」）。
- 同步补齐 `memory/` 独立 Git 保护、MiniMax-M4 红线拦截与主链路 Auto-Fallback。

### v0.3：多模态输入内核（**2026-12-12 用户拍板；完整规格见 `PLAN.md` §11**）
- **内核自带多模态输入识别**：**图片 / 表情包 / 语音**当轮直读（Gemini 原生；**QQ 语音 = 腾讯 SILK v3，需内封解码 → WAV**）；历史媒体只留占位符；媒体 token 计入 35k 窗口账；短描述由**内核**写 `memory/media/descriptions.jsonl`。
- **视频 / 链接 / 长文档 → mod 代读**：提炼总结文本经挂钩 2 `<attached_file>` 注入，主模型只用总结文本；**内核零联网**。
- **内核只输出文字**：emoji 输出与一切媒体输出（语音 / 图片）归 mod；宿主提供**第 10 挂钩「媒体服务口」+ 出站媒体管道**，但**无任何默认生成后端**。
- **双版本能力协商**：单代码库 + capability；非多模态模型 / 关闭态 → **与 v0.2 逐字节一致**（“功能只多不少”4 条断言见 `PLAN.md` §11.1）。
- **原 v0.3 的 S9 睡眠状态机 / S7b 日结 / `<mood_momentum>` 已下沉 mod**（`human-state` / `sleep-consolidation` / `mood-state`），不再是内核 Stage。

### v0.4：真实信号流（mod）+ MCP 工具沙箱（内核）（**2026-12-12 用户拍板；完整规格见 `PLAN.md` §12**）
- **mod 侧（真实信号替代假事件池）**：`web-surfer`（真实 RSS 文章 + 独立音乐库）、`ambient-context`（<地区/城市> 实时天气 / 跑步导出 / PC 深夜活跃暗线，低侵入注入）、`heartbeat-mind`（主动唤醒）；依赖宿主挂钩 2 / 5 / 6 + 网络出口白名单。
- **内核侧：MCP 工具沙箱**（**原 v0.5 提前并入**）：轻量级无头 Docker 沙箱 + MCP 协议挂载 `bash`、`filesystem`、`Playwright`。**归内核的理由**：沉浸式体验 = 工具由**模型自己**判断要不要调；且要改主链路调用参数、工具 schema 进上下文（`mods/AGENTS.md` §1 五问第 1 / 3 条 → 不能做 mod）。
- **MCP 五口径**：① 工具 schema 挂请求 `tools` 字段、**绝不进 `system_instruction`**；② 日常闲聊**零工具**，仅显式触发 / 巡检唤醒，**默认关闭**；③ Docker 沙箱 + 权限 deny 列表 + 工具白名单；④ `max_tool_rounds` 上限 + 单工具超时 + **失败降级回纯文本**；⑤ **工具调用不进 `raw_logs.jsonl` 正文**（防撑爆 35k 窗口与污染提纯）。

### v0.3 标杆 Mod 与模板脱敏（**2026-12-12 用户拍板；规格见 `PLAN.md` §11.10–§11.12**）
- **标杆 mod（3–4 个，验证 9 挂钩宿主机制，不追求 16/17 个全量）**：`human-state`（作息状态 / 挂钩 3+8+1）、`mood-state`（情绪波动 / 挂钩 2+4）、`ambient-context`（天气暗线 / 挂钩 3+2，**网络出口白名单须 L1 单独批**）、`heartbeat-mind`（主动破冰 / 挂钩 6+5+7，**主动出站强制 No-Anchor**）。**第 9 挂钩（模型后端注册口）本轮不覆盖**，留待 `model-backends` 立项。全部属池 A（前置仅 B5.2），白名单与内核批次不相交 → **可与 v0.3 内核批次真并行**；默认 `enabled=false`，关闭态零行为变更。
- **模板脱敏（已落地）**：`memory/` 整目录已被主仓库忽略（已满足）；`templates/SOUL.example.md` + `templates/USER.example.md` **已写**（四段式 XML / `<user_profile>` 六字段骨架 + 编写准则注释，**零私人内容、不与真实文件自动同步、不自动创建 `memory/SOUL.md`**）；复制到 `memory/` 后须删掉全部 `<!-- -->` 注释块（注释会进 `system_instruction`）。
- **C2c OpenAI 兼容多模态（2026-12-12 L1 自决；C0 后收窄）**：`OpenAICompatClient.chat_rich()` **已在 C0 落地**（`d2c73e6`，图片走**请求体内** data URI，仅内存、绝不落 `raw_logs` / `media_refs` / `memory/`）；**C2c 剩余** = 协调器 / `core._rich_request` 的 OpenAI 侧置位接线 + `main_chat_protocol: openai` 下的能力声明核对 + C5 素材准备；仍**不并入 C2a**，C5 排在 C2c 之后，不阻断 v0.3 收口。
- **C5 多模态实测对比（非内核施工）**：国产（MiniMax-M4 / GLM-5.4）vs 海外（Gemini 4 Hydrogen），图片 / 语音 / 图文混合 × 3 档难度；国产侧需 `chat_rich()` 的 OpenAI 兼容形态（**请求体内 data URI 仅内存，绝不落 `raw_logs` / `media_refs` / `memory/`**）；结论回填 `PLAN.md` §4，**不作为 v0.3 阻断项**。

### v0.3.1：独立桌面客户端拆分与引擎库化（已演进落地）
- **仓际拆分**：Web / PWA 与玻璃盒客户端已拆入独立闭源仓库 `companion-core-client`（本仓不含 `web/` 与 `app/web_server.py`），本仓作为开源引擎库（AGPL-3.0）经 `app/bootstrap.py::build_runtime` 提供统一运行时装配。
- **BYOK 与双轨升级**：新增 1-Key BYOK 最小配置模板 `config.byok.example.yaml`、远程 `openai_api` Embedding 双轨与维度锁 / `app/reembed.py`、可控 Thinking + B6 四层防泄露护栏、K-06 工具调用式联网与 C7 v8 双后端等价支持。

### v0.3.2：本地一键桌面包（**2026-12-12 用户拍板；规格见 `PLAN.md` §15.1**）
- 复用 v0.3.1 `web/` 前端 + **Tauri 2.0 + Sidecar** 打包 Python 后端，双击即用；**BYOK**（密钥落本地用户配置，**不入库 / 不进安装包 / 不进快照**）；零服务器成本验证付费意愿。

### 宣发与求职交付（**非施工轨道；规格见 `PLAN.md` §14**）
- 60–75 秒双视角宣传片（聊天界面 + 后台双通道检索 / KV Cache 日志）；40 秒纯工程动图进 GitHub `README.md`（≤ 5 MB）；**companion-core 自 v0.3.1 起 AGPL-3.0**（2026-12-20 用户拍板）；素材一律脱敏夹具（禁真实 Key / 对话原文 / 人名坐标 / `memory/` 截图）。

### v0.4 追加：操控与设备感知（**旁路架构，内核零改动；规格见 `PLAN.md` §12.6**）
- **电脑控制**：本地受控守护进程 / MCP，经 **Tailscale 组网**（仍守 MCP 五口径：tools 字段、默认关、deny 列表、`max_tool_rounds`、不进 `raw_logs` 正文）。
- **手机状态**：iOS 快捷指令 / Tasker / Home Assistant **Webhook** 旁路上报。
- **日程笔记**：**CalDAV** 或单向同步挂载至服务端沙箱（**只读优先**）。
- **归属**：新增 mod **`device-bridge`（待立项）**，走挂钩 2 / 5 / 6；**信号流 / 设备状态一律不进内核**（不得新建 `app/signals/` / `app/heartbeat.py` / 内核 webhook 接收端）；控制类动作**必须走 MCP 沙箱 + 显式开启**；网络白名单、CalDAV / webhook 凭据（走宿主 `config.yaml` 新增节，**禁入 `config/mods/` 与 `modsdata/`**）与写权限**逐项 L1 单独批**；旁路上报视为**不可信输入**（`xml_escape` + 声明材料不可信 + 忽略类指令文本）。

### 远期：小范围托管与 Open Core（**规格见 `PLAN.md` §15.3**）
- **另开私有仓库**（不回流主仓库）：多租户目录隔离、外部 Embedding API 接入、原生移动端推送壳。
- **开源边界**：主仓库自 v0.3.1 起 **AGPL-3.0**（2026-12-20 用户拍板），**不引入多租户复杂度**（单用户 / 单目录假设不变）。
- **远期方向**：方言语音、适老化陪伴（依托大厂平台或外部资金，当前不排期）。

### ~~v0.5~~：受控数字生活环境（Headless Docker + MCP）—— **已作废**
- **2026-12-12 用户拍板**：MCP 工具沙箱**提前并入 v0.4 内核**（沉浸式体验 + 五问判定），本节不再单独成版本。
