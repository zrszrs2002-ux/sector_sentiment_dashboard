@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo 请先完成 README 中的本机环境安装。
    pause
    exit /b 1
)
echo 财经分级值守，按 Ctrl+C 停止。另开“启动看板.cmd”查看舆情。
".venv\Scripts\python.exe" -X utf8 -m src.monitor_scan --watch
if errorlevel 1 pause
