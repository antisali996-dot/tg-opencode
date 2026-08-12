@echo off
rem === TG Bot 智能停止 ===
rem 1. 结束任务计划程序任务
schtasks /end /tn "tg-opencode-bot" >nul 2>&1
rem 2. 强杀 bot.py 进程
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object { $_.CommandLine -match 'bot\.py' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
rem 3. 验证是否全部停止
powershell -NoProfile -Command "Start-Sleep 2; if (Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object { $_.CommandLine -match 'bot\.py' }) { exit 1 } else { exit 0 }"
if %errorlevel%==0 (
    echo.
    echo [OK] TG Bot 已停止
) else (
    echo.
    echo [!] 仍有 bot 进程残留，请手动检查任务管理器
)
echo.
pause
