@echo off
chcp 65001 >nul
cd /d "%~dp0"

where py >nul 2>&1
if %errorlevel%==0 (
    py -3 menu_install.py uninstall
) else (
    python menu_install.py uninstall
)

echo.
pause
