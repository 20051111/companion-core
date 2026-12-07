# Companion-Core 项目级工程规范（./AGENTS.md）



本文件与全局 `~/.pi/agent/AGENTS.md` 叠加加载；路径映射、验证命令与目录红线以本文件为准。



---



## 1. 路径占位符与命令映射



> 注：本项目路径包含中文字符，在 Git Bash / PowerShell 传参时一律使用双引号包裹；向 `wt.exe`、`powershell.exe -File` 等原生 Windows 程序传参前须按全局规范转换路径。



- **`<repo_root>` / `<project_dir>`**：`C:\Users\Danil\Desktop\合集\LLM\伴侣`

- **Python 运行环境**：`.venv/Scripts/python.exe`（严禁裸调系统全局 `python`；依赖管理优先使用 `uv` 或项目 `.venv`）

- **`<verify_cmd>`**：`.venv/Scripts/python.exe -m pytest -q -m "not integration" && .venv/Scripts/python.exe -m py_compile app/*.py`

- **`<build_cmd>`**：`N/A`（纯 Python 本地后端）。依赖变更时执行（**本机 `.venv` 由 uv 0.13.13 创建，内部无 `pip`，严禁再写 `.venv/Scripts/pip.exe`**）：
  `"C:/Users/Danil/AppData/Roaming/Python/Python314/Scripts/uv.exe" pip install -r requirements.txt --python "C:/Users/Danil/Desktop/合集/LLM/伴侣/.venv/Scripts/python.exe"`
  （`uv.exe` 不在 PATH 上，必须用上述绝对路径；`uv pip list --python <venv python>` 可只读核验已装依赖）

- **`<deploy_cmd>`**：`N/A`（本地终端启动：`.venv/Scripts/python.exe app/cli_chat.py`）



---



## 2. 目录红线与双 Git 仓库隔离



本项目存在**嵌套独立 Git 仓库**（`memory/` 为用户个人数据独立仓库），各层必须严格遵守以下隔离红线：



1. **主仓库 `.gitignore` 强制忽略**：`config.yaml`、`memory/`、`data/`、`.env`、`*.db`、`*.jsonl`、`__pycache__/`、`.venv/`。仓库内仅允许提交模板文件 `config.example.yaml`。

2. **禁止污染生产数据**：L2/L3 编写或运行任何测试与验证脚本时，**严禁读写根目录下的 `memory/` 与 `data/episodic.db`**。所有单元测试必须使用 `pytest` 的 `tmp_path` 隔离目录。

3. **禁止越权提交敏感信息**：`git commit` 前必须确认 `git status` 不包含真实 API Key、个人对话日志或 `memory/` 子目录。



---



## 3. 测试隔离铁律（`<verify_cmd>` 离线秒跑）



- **零真实网络请求**：`<verify_cmd>` 默认路径下，Gemini 4 Hydrogen、GLM-5.4、MiniMax-M4 必须全部 Mock/Stub，严禁在单元测试中发起真实外部 API 请求。

- **Embedding 本地模型隔离**：`BAAI/bge-m3` 单元测试默认注入轻量假向量生成器（固定维度 L2 归一化），严禁在常规单测中加载完整模型权重。涉及真实模型或真实 API 的测试必须标记 `@pytest.mark.integration`，默认跳过。



---



## 4. 项目核心架构红线（L3 施工严禁违背）



1. **协议无关入口**：`app/core.py` 必须暴露唯一核心入口 `handle_turn(text: str, media: list | None = None) -> list[str]`；CLI 与后续 QQ 网关仅作薄适配器。

2. **日志只增不改与多模态解耦**：`raw_logs.jsonl` 仅允许追加写入（含自增 `msg_id`、`ts`、`role`、`text`、`media_refs`）；`media_refs` 仅存本地路径与元信息，**严禁存入 Base64**。

3. **显式关闭 Thinking**：主对话（Gemini 4 Hydrogen）及后台 Worker（GLM-5.4、MiniMax-M4）在 SDK/API 调用参数中均须显式关闭深度思考。

4. **Prompt Cache 静态头部锁死**：`system_instruction` 仅允许拼接静态 `<soul>` 与 `<user_profile>`，**严禁混入时间戳、动态状态或召回记忆**；`<recalled_memories>` 与 `<turn_context>` 一律拼在最新一条用户消息前。

5. **严禁全文重写 `USER.md`**：`USER.md` 仅允许 Python 代码按结构化区块（`[Hard_Constraints]` / `[Shared_Glossary]` / `[Current_Context]`）确定性追加或更新，严禁让 LLM 全文覆写；程序自动修改前必须在 `memory/` 内执行 `git commit`。



---



## 5. 按需读取文档索引



施工或拆单前涉及具体算法公式、表结构或阶段验收标准时，按需 `read` 以下文件：



| 场景 | 必读文件 |

| :--- | :--- |

| 查看完整技术栈、三层漏斗公式、35k/15k 断点算法、SQLite Schema、XML 规范 | `ARCHITECTURE.md` |

| 查看当前 Stage 拆解、里程碑勾选状态与验收标准 | `PLAN.md` |

