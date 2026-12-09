# Companion-Core

> **当前版本 v0.1.6**（2026-12-09）。单机运行、数据 100% 本地的长期 AI 伴侣后端。用「虚拟内存换页 + 本地向量库 + 动态系统档案」解决长期对话的三大痛点：**上下文腐烂、人设漂移、延迟与成本失控**。

零重型框架，纯 Python，SQLite + JSONL，任何 OpenAI 兼容 API 都能接。

## 她能做什么

- **记得你说过的话**：聊天攒到 35k token 自动切块归档，GLM 提纯成原子事实存向量库；下次聊到相关话题，三层漏斗检索（噪音门 → 双通道语义 → 锚点路由）把记忆拼回上下文
- **人设不漂**：`SOUL.md` 静态锁在 system_instruction 头部吃满 Prompt Cache，动态内容（召回记忆、时间）只拼在最新消息前
- **像真人聊天**：模型一次回复用 `|||` 拆成多条气泡，按字数延迟发送；你连发几句她会合并成一轮再回
- **QQ 接入**：OneBot v11 正向 WebSocket（LLBot / NapCat 等协议端），私聊为主，管理员可用斜杠命令
- **终端也能用**：同一个核心，`启动聊天.bat` 开终端聊，`启动QQ机器人.bat` 走 QQ，共用一份记忆
- **记忆快照**：对话里敲 `/snapshot`，把人设、原始对话、向量库一致性导出推送到 GitHub 私有仓库（`/snapshot dry` 只导出不推）；内核白名单采集 + 密钥扫描 + 滚动保留，API Key 永不上传

## 快速开始

### 1. 安装

```bash
git clone https://github.com/20051111/companion-core
cd companion-core
uv venv .venv --python 3.12          # 或 python -m venv .venv
uv pip install -r requirements.txt --python .venv/Scripts/python.exe
```

Windows / Linux / macOS 均可（终端输入层的 IME 优化仅 Windows）。

### 2. 配置

```bash
cp config.example.yaml config.yaml
```

编辑 `config.yaml`，填三样东西：

| 字段 | 说明 |
|---|---|
| `api_keys.*` / `endpoints.*` | 任意 OpenAI 兼容端点 + key（主对话、提纯、灾备三个槽位可指向同一服务） |
| `models.main_chat` | 主对话模型 ID |
| `models.fast_worker_a` | 记忆提纯模型 ID（便宜、关 thinking 的即可） |
| `models.embedding` | fastembed 支持的本地 embedding，默认 `Qwen/Qwen3-Embedding-0.6B`（首次运行自动下载 2.3 GB） |

主对话协议默认 `google`（原生 google-genai SDK）；用 OpenAI 兼容服务设 `models.main_chat_protocol: openai`。每个字段的含义见 `config.example.yaml` 注释。

### 3. 写人设

```
memory/
├── SOUL.md     # 她的人设（四段式 XML：<identity> <world_anchors> <behavioral_rules> <protocol>）
└── USER.md     # 你的极简画像（<name> <location> <background> <schedule> <interests> <communication>）
```

两个文件都是纯文本，手写。写法参考 `ARCHITECTURE.md` §4.2 和 §7。

### 4. 聊

**终端**：双击 `启动聊天.bat` 或 `.venv\Scripts\python.exe app\cli_chat.py`

**QQ**：
1. 装一个 OneBot v11 协议端（推荐 [LLBot](https://github.com/LLOneBot/LLOneBot)，也兼容 NapCat / Lagrange），用小号扫码登录，开正向 WebSocket 服务端 `127.0.0.1:3001`
2. `config.yaml` 填 `qq.enabled: true` + `qq.admin_user_ids: [<你的大号>]`
3. 双击 `启动QQ机器人.bat` 或 `.venv\Scripts\python.exe app\qq_bot.py`
4. 用大号给她发消息

服务器部署（Windows 计划任务 + 记忆自动备份）见 [`deploy/README.md`](deploy/README.md)。

## 斜杠命令

| 命令 | 作用 |
|---|---|
| `/stats` | 活跃窗口 token 数、游标、记忆条数 |
| `/search <关键词>` | 在向量库里搜记忆，看相似度分数 |
| `/history [n]` | 最近 n 条原始记录（默认 20） |
| `/prompt` | 看上一轮发给模型的完整 prompt（验证缓存头部是否锁死） |
| `/evict` | 强制切块归档（不看 35k 门槛） |
| `/exit` | 退出（QQ 侧只停网关，协议端继续跑） |

## 架构一瞥

```
用户输入 ─▶ TurnCoordinator（防抖/合批/抢占）
              └▶ CompanionCore.handle_turn
                    ├▶ ContextBuilder    SOUL+USER（静态头部） + 召回记忆 + 时间 + 活跃窗口
                    ├▶ ChatClient        主模型（关 thinking）
                    ├▶ split_bubbles     ||| 拆条
                    └▶ MemoryPager       ≥35k 时切 15k → GLM 提纯 → 向量库
```

详细设计：数据流、Schema、检索公式、换页算法、版本路线图 → [`ARCHITECTURE.md`](ARCHITECTURE.md)

## 测试

```bash
.venv/Scripts/python.exe -m pytest -q -m "not integration"     # 506 passed，零网络、零真实模型
```

全部单测用 `FakeClient` / `FakeEmbedder` / `tmp_path`，不碰真实 API、真实 embedding、`memory/`、`data/`。

## 数据主权

- 所有数据在本机：`memory/`（人设、流水账、归档、媒体）、`data/episodic.db`（向量库）
- `config.yaml` / `memory/` / `data/` 全在 `.gitignore`，仓库里只有 `config.example.yaml`
- `memory/` 设计为独立 Git 仓库（部署脚本会初始化），可推到**私有**仓库做备份，与代码仓库分离
- `raw_logs.jsonl` 只增不改，随时可完整回放

## License

MIT
