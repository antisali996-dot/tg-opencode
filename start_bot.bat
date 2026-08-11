@echo off
chcp 65001 >nul
schtasks /run /tn "tg-opencode-bot"
if %errorlevel%==0 (
    echo.
    echo [OK] TG Bot 已启动
    echo 若已在运行则忽略上方提示
) else (
    echo.
    echo [!] 启动失败，可能已在运行
)
echo.
pause
