@echo off
REM =====================================================================
REM deploy/local.bat —— 服务器本地覆盖（模板：deploy/local.example.bat）
REM 被 启动QQ机器人.bat 在最开头 call；本文件被 .gitignore 忽略，升级不会覆盖。
REM 只放"部署环境决定"的东西，不放任何密钥（token 走 data\snapshot_token.txt）。
REM 用法：copy deploy\local.example.bat deploy\local.bat，然后按需取消注释。
REM =====================================================================

REM ---- 1. HuggingFace 镜像（国内服务器无法直连 huggingface.co 时必开）----
REM fastembed 下载 Qwen/Qwen3-Embedding-0.6B 走此 endpoint；首次下载约 1.2 GB。
set HF_ENDPOINT=https://hf-mirror.com

REM ---- 2. native QQ 客户端桥接（LLBot CLI + 官方 QQ 客户端 hook 模式才需要）----
REM 有头模式下先清残留 QQ.exe，否则 LLBot 的 hook 会附着到错误实例。
REM taskkill /IM QQ.exe /F >nul 2>&1
REM 调 LLBot WebUI 拉 QQ 客户端并轮询 /api/login-info 等上线（脚本见 deploy\windows\native_launch.ps1）。
REM powershell -NoProfile -ExecutionPolicy Bypass -File "deploy\windows\native_launch.ps1" -WebUi http://127.0.0.1:3080 -TokenFile "llbot\bin\llbot\data\webui_token.txt"

REM ---- 3. 其它环境变量（按需）----
REM set HTTP_PROXY=http://127.0.0.1:7890
REM set HTTPS_PROXY=http://127.0.0.1:7890
REM set NO_PROXY=127.0.0.1,localhost
