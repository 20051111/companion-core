@echo off
REM Companion-Core QQ 机器人一键启动：LLBot 协议端（CLI 无 GUI，自动登录）+ QQ 网关
REM 双击运行；关闭本窗口即停止。
cd /d "%~dp0"
if not exist "llbot\bin\llbot\node.exe" (
    echo [错误] 找不到 llbot\bin\llbot\node.exe，请先解压 LuckyLillia-Desktop 并启动一次
    pause
    exit /b 1
)
if not exist "config.yaml" (
    echo [错误] 找不到 config.yaml
    pause
    exit /b 1
)
if not exist "llbot\logs" mkdir "llbot\logs"
echo [1/2] 启动 LLBot 协议端（自动登录小号；WebUI http://127.0.0.1:3080）...
start "LLBot" /min cmd /c "cd /d llbot\bin\llbot && node.exe --enable-source-maps --disable-warning=ExperimentalWarning llbot-core.js --instance default >> ..\..\logs\core.out 2>&1"
echo       等待 LLBot 登录（最多 60 秒）...
set /a WAITED=0
:waitloop
timeout /t 3 /nobreak >nul
set /a WAITED+=3
netstat -ano | findstr /R /C:"127.0.0.1:3001 .*LISTENING" >nul
if errorlevel 1 (
    if %WAITED% GEQ 60 (
        echo [警告] 60 秒内 LLBot 未就绪，网关会自动重连；可查看 llbot\logs\core.out
        goto startgw
    )
    goto waitloop
)
echo       LLBot 已就绪（%WAITED% 秒）
:startgw
echo [2/2] 启动 QQ 网关...
".venv\Scripts\python.exe" app\qq_bot.py
echo.
echo [网关已退出] 请关闭最小化的 LLBot 窗口以完全停止。
pause
