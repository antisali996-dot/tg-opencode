@echo off
rem === TG Bot 智能启动 ===
rem 1. 已在运行？直接提示
powershell -NoProfile -Command "if (Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object { $_.CommandLine -match 'bot\.py' }) { exit 0 } else { exit 1 }"
if %errorlevel%==0 (
    echo.
    echo [OK] TG Bot 已在运行
    echo.
    pause
    exit /b 0
)
rem 2. 启动任务计划程序任务
schtasks /run /tn "tg-opencode-bot"
rem 3. 等待并验证进程真实起来
powershell -NoProfile -Command "Start-Sleep 6; if (Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object { $_.CommandLine -match 'bot\.py' }) { exit 0 } else { exit 1 }"
if %errorlevel%==0 (
    echo.
    echo [OK] TG Bot 已启动
) else (
    echo.
    echo [!] 任务已触发但进程未确认，请查看 bot.log
    echo     或手动运行: venv\Scripts\python -u bot.py
)
echo.
pause
