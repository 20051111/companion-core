# 服务端诊断提示词 —— 主对话回复出现推理文本泄漏（2026-12-12）

> **用法**：整段复制给服务端 agent。本任务是**只读诊断 + 一次性受控修复**，不是 B5.3 实测的续测。
> **背景**：2026-12-12 16:55:29，助手的一条回复正文是一段自我纠错式的推理（「哦不，我上一条已经回了…再看 turn_context 说…」），不是正常的对话内容。

---

## 角色与边界

你是**诊断者**。本任务分两段：**第一段只读**，**第二段**只有在第一段得出明确根因后才允许做一处受控改动。

**全程禁止**：
- 改 `app/**`、`tests/**`、`mods/**`、`requirements.txt`、`config.example.yaml`、`deploy/**`、任何 `.md`
- `git commit` / `push` / `reset` / `checkout --` / `stash` / `add`
- 手工编辑 `memory/`、`data/` 下任何文件
- **重启或停止协议端（LLBot）**（今天已掉线 7 次，刚恢复）
- 在报告里写出 API Key、token、QQ 号

**第一段允许**：读文件、`grep`、`git log` / `git show`、查日志、查 WebUI 只读接口（鉴权口径见 `deploy/README.md` §3；**鉴权错了 1 次就停，不要试第 2 次**）。

**第二段允许**（仅在根因确认后）：改 `config.yaml` 的 `models.disable_thinking_kwargs` 一个键；重启**网关进程**（`app\qq_bot.py`），不动协议端。

---

## 第一段：只读诊断

### 1. 固定证据

1. `memory/raw_logs.jsonl`：找出 `ts` 对应 2026-12-12 16:55:29（本地时区）的 assistant 行，记下它的 `msg_id`。输出**只要**：`msg_id`、该行文本的字符数、其中是否出现 `turn_context` / `历史最后` / `重新生成` 这几个词（是/否）。**不要把原文贴进报告。**
2. 同一轮的 user 行：`msg_id`、字符数、是否含 `|||`。
3. 这条 assistant 文本里有没有 `|||` 分隔符？泄漏的是整条回复，还是多条气泡中的一条？

### 2. 当时的配置

4. `config.yaml` 的 `models` 节：`main_chat`、`main_chat_protocol`、`disable_thinking_kwargs` 三个值原样抄下。
5. `git log -1 --format="%h %ci" -- config.yaml` 不适用（该文件被忽略），改查：`config.yaml` 的文件修改时间（`dir /T:W config.yaml` 或 PowerShell `(Get-Item config.yaml).LastWriteTime`）。再查 `config.yaml.bak-b53`（今天 B5.3 实测前的备份，若还在）里同一个键的值。两者不同 → 说明是今天改的；相同 → 说明早就这样。
6. 服务器上有没有别的配置副本（`deploy\local.bat`、计划任务、服务包装脚本）在启动前覆盖或注入 `config.yaml` 的内容？`grep -rn "disable_thinking_kwargs" deploy\ *.bat *.ps1`。

### 3. 代码路径（只读，确认机制）

7. `app/llm.py` 的 `OpenAICompatClient.chat()`：确认 `disable_thinking_kwargs=False` 且未设 `thinking_effort` 时，请求里**既不传** `reasoning_effort` **也不传** `extra_body.thinking`。同时确认返回值只取 `message.content`，`reasoning_content`（若有）被丢弃。把相关行号记下。
8. 确认 `app/qq_bot.py` → `build_core()` → `_default_client_factory()` 这条链上，主对话 client 用的就是上面这个类，且没有别处给它传 `thinking_effort`。

### 4. 复现（只读，不发到 QQ）

9. 用项目 `.venv` 的 Python，在仓库根写一个**临时脚本到仓库外**（例如 `%TEMP%\probe_thinking.py`），直接构造 `OpenAICompatClient`，参数与 `config.yaml` 一致，**分别**用 `disable_thinking_kwargs=True` 和 `False` 各调 3 次。输入用固定的无害文本（例如 `system_instruction="你是一个简洁的助手。"`，`history=[]`，`user_text="今天有点累"`）。**不要用真实对话历史，不要用 `SOUL.md` / `USER.md`。**
10. 每次调用记录：`content` 的字符数、`content` 里是否出现「再看」「等等」「哦不」「应该」「不对」这类自我修正词、响应对象里有没有 `reasoning_content` 字段及其长度。只报统计，不贴全文。
11. 如果 SDK 响应对象拿不到 `reasoning_content`，说明拿不到即可，不要为此改代码或加依赖。

### 5. 排除项

12. `mod_host.enabled` 现在是 `false` 吗？`config/mods/` 下还有没有 `_probe.yaml`？`mods/_probe/` 还在吗？**若还在，这是第一优先级的问题**，先报告，不要自己删（等用户确认）。
13. `data/qq_bot.log` 里 16:54～16:57 之间有没有 `fallback`（兜底模型切换）相关行？那一轮的回复是不是 fallback 模型（MiniMax-M4）生成的？看 `app/llm.py` 里 fallback 的回执日志关键字，再去日志里 grep。
14. 今天 16:54 重启前后，主对话模型有没有变过（`git log --oneline -5 -- app/llm.py`、`config.yaml` 修改时间）？

---

## 第二段：受控修复（仅在根因确认后执行）

**进入条件**：第 4 步的复现显示 `disable_thinking_kwargs=False` 时泄漏**稳定出现或明显多于** `True`，**且**第 5 步确认该值不是刻意的生产配置。

15. 把 `config.yaml` 里 `models.disable_thinking_kwargs` 改为 `true`（只改这一个键，改前 `cp config.yaml config.yaml.bak-thinking`）。
16. **只重启网关**：结束 `app\qq_bot.py` 的 Python 进程，再用原来的方式启动网关（不要双击 `启动QQ机器人.bat`，那会再起一个协议端；直接 `.venv\Scripts\python.exe app\qq_bot.py`，或服务器平时的服务化方式）。确认日志出现 `onebot connected`，且 WebUI 仍 `loggedIn: true`。
17. 让用户发 3～5 条普通消息，观察是否还有推理文本泄漏。
18. 用第 9 步的脚本再跑一次 `disable_thinking_kwargs=True` 的 3 次调用，作对照。

**不满足进入条件** → 不改配置，把第一段的发现写进报告，停下。

---

## 停手条件（遇到即停，报告，等用户）

- 需要改 `app/**` 才能继续
- 复现脚本需要真实对话历史或 `memory/` 内容
- 鉴权失败 1 次
- 协议端掉线或登录态异常（**不重启**，记录时间点后报告）
- 第 12 步发现探针 mod 还在
- 根因指向 B5.3 的改动（`app/adapters/qq_gateway.py` / `app/qq_bot.py`）
- 任何你不确定是否影响生产数据的操作

---

## 报告格式

```markdown
## 推理文本泄漏诊断（YYYY-MM-DD HH:MM，执行者：服务端 agent）
### 证据
- 泄漏行：msg_id=N，字符数=N，含自我修正词=是/否，含 ||=是/否，整条/单气泡
- 配置：main_chat=…，protocol=…，disable_thinking_kwargs=…；config.yaml 修改时间=…；与 bak-b53 是否相同=…
### 机制
- llm.py 行号：请求参数 L…，返回取值 L…；fallback 是否参与=是/否
### 复现统计
- disable=true：3 次中泄漏 N 次，reasoning_content 长度=…
- disable=false：3 次中泄漏 N 次，reasoning_content 长度=…
### 结论
- 根因：一句话
- 置信度：高/中/低 + 依据
### 处置
- 已改 / 未改（原因）
- 改后观察：N 条消息，泄漏 N 次
### 其它发现
- 探针残留 / 配置漂移 / fallback 介入 / 其它
```

**报告里不出现**：Key、token、QQ 号、任何对话原文（包括复现脚本的输出全文）。
