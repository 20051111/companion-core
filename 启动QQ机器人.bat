@echo off
REM Companion-Core QQ 机器人一键启动：LLBot 协议端（CLI 无 GUI）+ QQ 网关
REM 双击运行；关闭本窗口即停止。首次/换设备需重新扫码：见 启动QQ机器人.bat 内说明。
cd /d "%~dp0"
if not exist "llbot\bin\llbot\node.exe" (
    echo [错误] 找不到 llbot\bin\llbot\node.exe，请先解压 LuckyLillia-Desktop 并启动一次
    pause
    exit /b 1
)
if not exist "llbot\bin\llbot\data\auth_token.txt" (
    echo [错误] 缺少 llbot\bin\llbot\data\auth_token.txt（LLBot Auth Token）
    pause
    exit /b 1
)
if not exist "config.yaml" (
    echo [错误] 找不到 config.yaml
    pause
    exit /b 1
)
echo [1/2] 启动 LLBot 协议端（WebUI http://127.0.0.1:3080，WebUI 密码见 llbot\bin\llbot\data\webui_token.txt）...
if not exist "llbot\logs" mkdir "llbot\logs"
start "LLBot" /min cmd /c ""llbot\bin\llbot\node.exe" --enable-source-maps --disable-warning=ExperimentalWarning "llbot\bin\llbot\llbot-core.js" --instance default >> "llbot\logs\core.out" 2>start "LLBot" /min cmd /c ""llbot\bin\llbot\node.exe" --enable-source-maps --disable-warning=ExperimentalWarning "llbot\bin\llbot\llbot-core.js" --instance default >> "llbot\logs\core.out" 2>&1"1"
timeout /t 15 /nobreak >nul
echo [2/2] 启动 QQ 网关...
".venv\Scripts\python.exe" app\qq_bot.py
echo.
echo [网关已退出] 关闭本窗口并结束 LLBot 窗口即可完全停止。
pause
