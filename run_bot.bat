@echo off
rem 防双开：已有 bot.py 进程则直接退出
powershell -NoProfile -Command "if (Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object { $_.CommandLine -match 'bot\.py' }) { exit 1 }"
if %errorlevel%==1 exit /b 0
rem 相对脚本目录运行（支持任意安装位置）
cd /d "%~dp0"
"%~dp0venv\Scripts\python.exe" -u "%~dp0bot.py" >> "%~dp0bot.log" 2>&1
