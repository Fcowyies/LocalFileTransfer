@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 局域网传文件服务

where py >nul 2>&1
if %errorlevel%==0 (
    py -3 fileshare.py
) else (
    python fileshare.py
)

echo.
echo 服务已退出。按任意键关闭窗口。
pause >nul
