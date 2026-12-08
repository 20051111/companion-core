@echo off
REM Companion-Core 终端聊天启动器
REM 双击本文件即可进入聊天窗口；输入 /exit 退出。
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo [错误] 找不到 .venv\Scripts\python.exe
    echo 请确认本文件位于项目根目录，且 .venv 未被移动。
    pause
    exit /b 1
)
if not exist "config.yaml" (
    echo [错误] 找不到 config.yaml
    echo 请先执行: copy config.example.yaml config.yaml 并填入 API Key 与模型名。
    pause
    exit /b 1
)
if not exist "memory\SOUL.md" (
    echo [错误] 找不到 memory\SOUL.md（人设文件）
    pause
    exit /b 1
)
if not exist "memory\USER.md" (
    echo [错误] 找不到 memory\USER.md（用户档案）
    pause
    exit /b 1
)
echo 正在启动 Companion-Core ... 输入 /stats 查看状态，/exit 退出。
echo.
".venv\Scripts\python.exe" app\cli_chat.py
if errorlevel 1 (
    echo.
    echo [退出码 %errorlevel%] 程序异常结束，上方是报错信息。
)
pause
