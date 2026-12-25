# Companion-Core

一个运行在你自己设备上的**长期 AI 伴侣内核**——聊上几个月依然记得你们的过往、不会越聊越失忆，也不会聊着聊着变回礼貌疏离的客服。

> [!TIP]
> **只想直接开聊，不想碰代码和命令行？**  
> 本仓库是开源核心引擎。如果你希望**开箱即用**，请直接前往配套桌面客户端发布页 **[companion-core-client Releases](https://github.com/20051111/companion-core-client/releases)** 下载安装包：Windows 一键安装，自带独立聊天窗口、记忆透视面板与多角色切换，填入自己的 API Key 即可开聊，无需安装 Python 或配置环境。  
> 如果你想**自行部署、接入个人 QQ 机器人、研究记忆架构或二次开发**，欢迎继续往下看。

> **版本状态：`v0.3.1`（内核设计已冻结）** · GNU AGPL-3.0  
> v0.3.1 核心引擎设计已定型并冻结，后续仅做 Bug 修复与稳定性维护，不再向内核堆叠新机制；新体验将通过可插拔扩展（Mod）与独立客户端推进。

---

## 第一部分：给普通用户的 Q&A

### Q1：这到底是什么？和我直接用网页版 ChatGPT / Gemini / 豆包有什么区别？

网页版 AI 更像**随叫随到的工具**，而 Companion-Core 想做的是**能陪你聊很久的固定对象**。

用网页 AI 长期聊天，通常会很快撞上三堵墙：
- **聊久了就失忆**：对话一长，旧消息被挤掉，不得不开新窗口从头自我介绍。
- **越聊越变味**：慢慢变得机械、啰嗦、爱列一二三点，像在回复工单。
- **回忆锁在别人手里**：换个模型或换家平台，相处几个月的默契瞬间清零。

Companion-Core 把**记忆、性格和相处节奏**从大模型里抽离出来，单独保存在你自己的设备里。**底下的大模型以后随时可以换，但那个「一直认识你的人」不会丢。**

---

### Q2：我不会写代码，也不懂命令行，能直接用吗？

**可以。**

- **完全不想折腾（推荐）**：直接前往 [companion-core-client Releases](https://github.com/20051111/companion-core-client/releases) 下载桌面客户端，像装普通软件一样双击安装，填上你的 API Key 就能开始聊。
- **愿意稍微折腾一下**：可以直接用本仓库，在本地命令行里聊，或者把它接成你自己的 **QQ 私人机器人**，在常用的聊天软件里全天在线。

---

### Q3：聊起来具体是什么感觉？真的不像机器人吗？

它专门针对「日常微信/QQ 聊天习惯」打磨过交互细节：

- **支持连发消息，不抢话**：你可以把一句话拆成三四条短消息连着发，它会等你把话说完再一起理解、统一回复；如果它还没回完你又补了一句，它会结合新话重新组织回答，不会答非所问。
- **短气泡回复，不甩小作文**：回复会拆成自然的几条短消息，而不是动不动丢给你一大段带小标题的书面长文。
- **能直接看图、听语音，也能按需上网查**：直接发图片、表情包或语音给它，不用你手动打字转述；聊到需要查最新资讯的话题时，也能按需联网查完再跟你聊。
- **隔天重逢不生疏**：隔了一整天甚至几天再找它，它知道你们最近大概在忙什么，能自然接上话茬，不会每次都像刚重启一样生硬。

---

### Q4：它的「长期记忆」真的靠谱吗？聊几个月不会忘吗？

它不是把所有聊天记录硬塞进对话框，而是像人一样**分层次记事、按需回想**：

- **眼前聊得顺，过往不丢弃**：当前对话始终保持流畅热乎；聊满一段后，系统会在后台把值得记住的事悄悄提炼归档，不会突然断片。
- **伏笔能翻出来**：几周甚至几个月前聊过的事，你顺嘴问一句「上次那事后来怎么样了」，它能自己从过往记忆里翻出来接上。
- **记住你们专属的默契**：你们之间的称呼、黑话、常用缩写，以及你的近况、雷区和重要安排，都会单独记牢，不会因为时间久了就淡忘。

---

### Q5：听说它还能有作息、心情，甚至主动找我聊？会不会很吵？

**不会吵，因为这些「活人感」能力全部做成独立开关，默认全关，想要哪项才开哪项。**

如果你只想要一个安静、记性好、随时秒回的聊天对象，全部保持关闭即可；如果你希望它更像「在自己生活节奏里的伴侣」，引擎内置了 **9 个可选扩展**，随时按需开启：

- **有自己的作息（`sleep_rhythm`）**：到了睡觉时间会慢慢收尾、准点休息；你半夜发的消息不会丢，等它醒来会一口气看完再认真回你。
- **有淡淡的情绪余温（`mood_climate`）**：有轻微的心情和亲近度变化，不会每天早上都重置成一模一样的「出厂情绪」。
- **托付的事准点守约（`routine_keeper`）**：你说「晚上八点提醒我吃药 / 开会」，它会准点来叫你，日常习惯也能温和照看。
- **有分寸的主动搭话（`mind_spark`）**：惦记着你们没聊完的事或快到的安排时，会在合适时机主动发一句；**如果你没回，它会懂事停下来，绝不刷屏打扰**。
- **懂节假日和你们的纪念日（`life_calendar`）**：知道法定节假日、调休补班和你的重要日程。
- **只在该关心时提天气（`weather_sense`）**：平时绝不当天气播报员，只在骤冷骤热、大雨或久阴放晴这类天气里顺嘴关心一句。
- **夜间悄悄复盘（`night_digest`）**：夜里安静梳理白天的对话，沉淀这几天的阶段印象，顺手整理日程和书影音清单。
- **共同的书影音游架（`shared_shelf`）**：记住你们聊过的书、电影、番剧和游戏，下次再聊不用从头科普。
- **顺手帮你看链接（`link_reader`）**：丢给它一两条网页链接，它能顺手读完正文再接着跟你讨论。

---

### Q6：性格可以自己定吗？聊久了会不会突然「出戏」？

- **人设完全归你定义**：它的性格、说话语气和你的个人背景，就是你本地的两个纯文本文件，随时可以打开微调；系统绝不会偷偷让 AI 重写你的底稿。
- **防「出戏」与防泄露**：就算开启了大模型的深度思考能力，系统也会把它的内部草稿、思考过程和「作为一名 AI……」之类的元叙事严严实实挡在门外，不会漏进聊天框破坏气氛。

---

### Q7：要花钱吗？贵不贵？

- **项目本身免费开源**，没有任何平台会员费或抽成。
- 你只需要自备大模型的 **API Key**（支持 Google Gemini 以及各类 OpenAI 兼容服务商，只填一个 Key 就能跑通全链路），按实际聊天量直接向模型服务商付费。
- 架构上专门针对长期对话做了缓存固定与思考按需降级（简单寒暄自动省流），日常长期聊的成本比直连裸调低得多。

---

### Q8：我的聊天记录隐私安全吗？以后换电脑怎么办？

- **100% 本地保存**：原始对话记录、记忆数据库、图片语音和人设文件全部存在你自己的电脑或服务器上，不经过任何第三方中转平台。
- **随时打包带走**：内置一键备份功能，可以把全部记忆安全同步到你自己的私有 GitHub 仓库（上传前会自动扫描拦截 API Key 等敏感信息，防止误传），换电脑或换服务器也能把整个「它」完整迁移过去。

---

## 第二部分：技术架构与快速上手

本节面向开发者，简述 `companion-core` v0.3.1 的核心设计边界、运行机制与接入方式。完整工程规约、算法公式与演进记录见 [`ARCHITECTURE.md`](ARCHITECTURE.md)。

### 设计定位与冻结说明

- **轻量、零重型框架**：纯 Python（SQLite + JSONL + NumPy），无 LangChain / 重型 Agent 框架依赖。
- **协议无关，可作为引擎库嵌入**：核心收敛于同步单轮契约 `handle_turn(text, media) -> list[str]` 与异步会话协调层 `TurnCoordinator`；终端 CLI、QQ 网关及独立桌面客户端均作为薄适配器接入，通过 `app/bootstrap.py::build_runtime` 装配单工作区完整运行时。
- **v0.3.1 内核冻结**：核心记忆管线、上下文拼装、多模态能力协商、输出防泄露护栏与 12 挂钩 Mod 宿主均已定型，后续仅做缺陷修复，不在内核新增业务特性。

![Companion-Core 架构概览](core_graph.svg)

---

### 核心架构速览

1. **虚拟内存式换页与多轨记忆**
   - **软硬对齐换页**：活跃窗口达到 `35k` token（本地 `tiktoken` 离线估算，零网络计数）时，在目标 `15k` 位置的 `±5` 轮缓冲带内，严格按完整 `(User, Assistant)` 轮次边界、结合时间间隔与相邻语义跳变切出最旧对话，保留约 `20k` 热上下文防断片。启用 `night_digest` 时可切换为每日夜间反刍后统一换页。
   - **SQLite 单库多轨存储**：
     - `event`（情景记忆）：带绝对日期/时间戳与切块标识，检索结合余弦相似度、带访问次数抗衰减的时间新鲜度与重要度打分，支持同切块/邻近时间窗的邻域回捞。
     - `glossary`（私有词条）：按词条名与相似度双阈值 Upsert 覆盖，豁免时间衰减，走独立召回池并叠加 SQLite `FTS5 (trigram)` 候选补充。
     - 可选双轨扩展（`c7_enabled` / `c7e_enabled`）：提纯结果进一步分流为近期硬事实（`hard_facts`）、用户画像增量队列（夜间确定性日结，写入 `USER.md` 前强制在 `memory/` 独立 Git 仓提交，**严禁 LLM 全文覆写 `USER.md`**）与常规情景/词条。
   - **零 LLM 同步检索主链路**：噪音过滤 → 双通道向量检索（近期 + 远期 + 词条池）→ 内存锚点意图路由（回溯/决策两类特征短句向量常驻内存，动态放宽召回门槛或定向检索经验/原则类记忆）。
   - **双轨 Embedding 与维度锁**：默认本地 CPU 运行 `fastembed`（`Qwen/Qwen3-Embedding-0.6B`，1024 维），亦支持远程 OpenAI 兼容 `/embeddings`；启动时校验库内模型名与向量维度严防静默混用，提供离线与在线 Re-embed 工具（`python -m app.reembed` / `/reembed`）。

2. **Prompt Cache 锁死与可控 Thinking 护栏**
   - **静态头部逐字节固定**：`system_instruction` 仅放静态 `SOUL.md` 与 `USER.md`，跨轮不变以吃满 KV Cache；动态召回记忆、词条、6h 空闲近况摘要（`<recent_sessions>`）、时间上下文与 Mod 注入块统一挂载在最新用户消息前并做 XML 转义。OpenAI 兼容渠道另支持显式 Prompt Cache 策略（`openrouter` / `key` / `both`，遇 400 自动回退）。
   - **分档 Thinking 与四层防泄露护栏**：主对话通过 `models.main_chat_thinking_effort`（`none` / `low` / `medium` / `high`）控制思考档位，支持简单寒暄回合自适应免思考降级及连发打断时的流式连接止损。`none` 时旁路护栏；非 `none` 时代码强制生效四层护栏（`<bubble>` 白名单提取并兼容 `|||` 回退、解析层隔离 `reasoning_content`、`</think>` 硬截断、发送前元叙事熔断与空结果静默重试一次）。后台 Worker 默认保持关闭思考，同时允许为物理上拒绝关闭思考的模型单独配置档位。

3. **会话协调、联网与容错**
   - `TurnCoordinator` 处理动态防抖、连发合批与生成中打断抢占，确保交互自然且不重复落盘。
   - OpenAI 协议下可按需启用标准 function-tool 联网搜索（模型自主触发，引擎直连 Serper / Tavily 执行并回灌结果，不依赖中转站私有字段）。
   - 支持主链路 Auto-Fallback（连续失败或单次超时切备用槽位重试本轮）、提纯故障延迟缓存（`pending` 落盘恢复后自动或手动补齐）与单线程后台调度器。

4. **多模态能力协商**
   - `app/capabilities.py` 对配置声明与主/备客户端能力取交集协商；开启后支持图片、表情包与语音原件当轮直读（语音惰性加载 PyAV 解码并受时长/字节/条数/像素闸门约束），同时落盘短描述至 `memory/media/`。
   - `memory/raw_logs.jsonl` 严格只增不改、仅存路径与元信息，**严禁存入 Base64**。关闭态或纯文本模型下与纯文本链路逐字节一致。

5. **12 挂钩隔离式 Mod 宿主**
   - `app/mod_host.py` 提供生命周期、动态区注入、只读数据视图、隔离自有存储（限定在 `modsdata/<name>/`，受大小/扩展名/密钥扫描约束）、主动出站、定时调度、统一异常隔离、推理闸门（消息照常落盘、回复挂起至唤醒）、模型后端注册、媒体服务、跨 Mod 只读协作与动态规则匹配总线。
   - 宿主与全部 9 个内置 Mod 出厂默认 `enabled: false`，关闭态零 import、零行为变更；单 Mod 异常由宿主隔离，不影响主链路。

---

### 快速开始（1-Key BYOK 起步）

#### 1. 环境与安装

需要 **Python 3.12+**（推荐 `uv`），支持 Windows / Linux / macOS：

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

#### 2. 最小配置与人设初始化

复制 BYOK 模板与脱敏人设模板（`config.yaml` 与 `memory/` 已被 `.gitignore` 忽略）：

```bash
# Windows (CMD / PowerShell)
copy config.byok.example.yaml config.yaml
mkdir memory
copy templates\SOUL.example.md memory\SOUL.md
copy templates\USER.example.md memory\USER.md

# Linux / macOS
cp config.byok.example.yaml config.yaml
mkdir -p memory
cp templates/SOUL.example.md memory/SOUL.md
cp templates/USER.example.md memory/USER.md
```

编辑 `config.yaml`，最少填写两处即可跑通主对话、换页提纯、近况摘要与后台任务全链路：
- `api_keys.gemini`：填入 Google AI Studio Key（或任意 OpenAI 兼容服务商 Key）
- `models.main_chat`：填入目标主对话模型 ID
- 使用 OpenAI 兼容端点时，将 `models.main_chat_protocol` 改为 `openai` 并填写 `endpoints.gemini`（`base_url`）。全量项见 [`config.example.yaml`](config.example.yaml)。

> 提示：请按需改写 `memory/SOUL.md` 与 `memory/USER.md` 并删掉顶部的 `<!-- -->` 模板注释块；首次使用本地 `fastembed` 会自动下载权重（国内环境可设 `HF_ENDPOINT=https://hf-mirror.com`，或改用远程 `embedding_backend.kind: openai_api`）。Linux / 容器部署建议显式设置 `TZ=Asia/Shanghai`。

#### 3. 三种运行方式

- **终端 CLI**
  ```bash
  .venv/Scripts/python.exe app/cli_chat.py          # Windows 可直接双击 启动聊天.bat
  # Linux / macOS: .venv/bin/python app/cli_chat.py
  ```
- **QQ 网关（OneBot v11）**  
  部署支持 OneBot v11 正向 WebSocket 的协议端（如 [LLBot](https://github.com/LLOneBot/LLOneBot)、NapCat、Lagrange），在 `config.yaml` 开启 `qq.enabled: true` 并配置 `qq.admin_user_ids`，运行：
  ```bash
  .venv/Scripts/python.exe app/qq_bot.py            # Windows 可直接双击 启动QQ机器人.bat
  ```
  服务端长期部署见 [`deploy/README.md`](deploy/README.md)。
- **作为 Python 引擎库嵌入**
  ```python
  from pathlib import Path
  from app.bootstrap import build_runtime

  runtime = build_runtime(Path("config.yaml").resolve())
  try:
      # 一次性同步调用（脚本 / 测试）
      bubbles = runtime.core.handle_turn("你好")
      # 长期在线前端请经 runtime.coordinator.submit(...) 投递，以启用防抖、合批与抢占
  finally:
      runtime.close()
  ```

---

### 常用管理命令

CLI 与 QQ 管理员私聊共用同一指令注册表：

| 命令 | 作用 | 可用端 |
| :--- | :--- | :--- |
| `/stats` | 查看活跃窗口 token、游标、记忆分布与兜底状态 | CLI / QQ 管理员 |
| `/search <关键词>` | 检索本地记忆库，查看命中通道与相似度分数 | CLI / QQ 管理员 |
| `/history [n]` | 查看最近 `n` 条原始对话日志 | CLI / QQ 管理员 |
| `/prompt` | 预览上一轮发送给主模型的完整上下文结构 | CLI / QQ 管理员 |
| `/evict` | 手动触发一次切块归档与记忆提纯 | CLI / QQ 管理员 |
| `/snapshot [dry]` | 一致性导出并推送记忆快照至私有 Git 仓库（`dry` 仅本地校验） | CLI / QQ 管理员 |
| `/purify` · `/digest [now]` · `/reembed [dry]` | 补齐延迟提纯 / 查看或生成近况摘要 / 在线重算向量库 | 仅 CLI |
| `/mood` `/weather` `/cal` `/sleep` `/remind` `/night_digest` `/spark` `/shelf` `/link` `/match` | 启用对应 Mod 后的状态与管理命令 | CLI / QQ 管理员 |

---

### 目录概览与离线测试

```text
companion-core/
├── app/                # 核心引擎：上下文拼装、三层检索、换页提纯、Thinking 护栏、多模态、Mod 宿主、CLI/QQ 适配
├── mods/               # 9 个内置 Mod 源码与 Mod 规范文档（MODLIST.md / MOD_SPEC.md / AGENTS.md）
├── config/mods/        # Mod 声明模板（*.example.yaml 入库，本地 *.yaml 忽略）
├── templates/          # 脱敏人设与用户档案模板
├── deploy/             # Windows 服务器部署脚本与运维说明
├── tests/              # 全离线隔离单元测试套件
├── memory/             # [本地忽略，独立 Git 仓] 人设档案、只增对话日志、近况摘要、媒体与归档
├── data/               # [本地忽略] SQLite 数据库、快照配置与运行日志
└── modsdata/           # [本地忽略] Mod 隔离运行态数据
```

常规单元测试全离线运行（自动阻断真实网络 socket、使用 Fake 客户端与轻量假向量、`tmp_path` 隔离，绝不触碰根目录生产数据）：

```bash
.venv/Scripts/python.exe -m pytest -q -m "not integration"
.venv/Scripts/python.exe -m py_compile app/*.py
```

---

### 相关文档与开源协议

- 架构设计与演进记录：[`ARCHITECTURE.md`](ARCHITECTURE.md)
- 配置模板：[`config.byok.example.yaml`](config.byok.example.yaml)（推荐起步） · [`config.example.yaml`](config.example.yaml)（全量项）
- Mod 清单与开发标准：[`mods/MODLIST.md`](mods/MODLIST.md) · [`mods/MOD_SPEC.md`](mods/MOD_SPEC.md)
- 服务器部署指南：[`deploy/README.md`](deploy/README.md)

**License**：本仓库自 v0.3.1 起采用 **[GNU AGPL-3.0](LICENSE)** 开源（历史版本标签保留原 MIT 授权）。官方独立桌面客户端（[companion-core-client](https://github.com/20051111/companion-core-client/releases)）作为独立项目分发，不含本仓库源码，本仓库的开源授权不影响你自行部署、修改与二次开发。
