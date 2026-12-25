@echo off
REM Companion-Core 终端聊天启动器
REM 双击本文件即可进入聊天窗口；输入 /exit 退出。
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo [错误] 找不到 .venv\Scripts\python.exe
    echo 请确认本文件位于项目根目录，且已使用 uv 创建 .venv 虚拟环境。
    pause
    exit /b 1
)
if not exist "config.yaml" (
    echo [错误] 找不到 config.yaml
    echo 推荐 BYOK 快速起步: copy config.byok.example.yaml config.yaml
    echo 如需全量参数模板:   copy config.example.yaml config.yaml
    echo 复制后请在 config.yaml 中填入 API Key 与主对话模型名。
    pause
    exit /b 1
)
if not exist "memory\SOUL.md" (
    echo [提示] 未在默认目录找到 memory\SOUL.md（若已在 config.yaml 自定义 paths.memory_dir 可忽略）。
    echo        使用默认目录时，可从 templates\SOUL.example.md 复制到 memory\SOUL.md 并删除顶部注释块。
)
if not exist "memory\USER.md" (
    echo [提示] 未在默认目录找到 memory\USER.md（若已在 config.yaml 自定义 paths.memory_dir 可忽略）。
    echo        使用默认目录时，可从 templates\USER.example.md 复制到 memory\USER.md 并删除顶部注释块。
)
echo 正在启动 Companion-Core ... 输入 /stats 查看状态，/exit 退出。
echo.
".venv\Scripts\python.exe" app\cli_chat.py
if errorlevel 1 (
    echo.
    echo [退出码 %errorlevel%] 程序异常结束，上方是报错信息。
)
pause
