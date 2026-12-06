@echo off
chcp 936 >nul
cd /d "%~dp0"
echo 正在以管理员权限启动铲屎官，请在 UAC 弹窗中选择"是"...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\run_as_admin.ps1" %*