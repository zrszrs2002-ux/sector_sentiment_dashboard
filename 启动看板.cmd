@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0" || exit /b 1
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -X utf8 launch_dashboard.py %*
) else (
    python -X utf8 launch_dashboard.py %*
)
if errorlevel 1 (
    echo 看板无法运行，请检查项目的 Python 环境和依赖。
    pause
    exit /b 1
)
