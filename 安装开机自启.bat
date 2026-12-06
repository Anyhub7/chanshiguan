@echo off
chcp 936 >nul
rem 一键安装「铲屎官」开机自启：登录后第一个以最高权限静默启动
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install_autostart.ps1"
echo.
pause