# 注册 / 卸载「铲屎官」开机自启（登录即启动，最高权限，无 UAC 弹窗）
#
#   注册：  .\scripts\install_autostart.ps1
#   卸载：  .\scripts\install_autostart.ps1 -Remove
#
# 说明：任务计划程序在用户登录时以“最高权限”拉起 exe，因此不会弹 UAC，
# 也不依赖双击。之所以是“登录时”而不是“开机时”，是因为带界面的程序
# 必须在有桌面会话之后才能启动；系统服务无法显示托盘图标。

param(
    [switch]$Remove,
    [string]$Exe = ""
)

$ErrorActionPreference = "Stop"
$taskName = "铲屎官"

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$isAdmin = (New-Object Security.Principal.WindowsPrincipal($identity)).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator
)
if (-not $isAdmin) {
    Write-Host "需要管理员权限，正在申请提权……"
    $shell = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
    if (-not (Test-Path $shell)) { $shell = "powershell.exe" }
    $argLine = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`""
    if ($Remove) { $argLine += " -Remove" }
    Start-Process -FilePath $shell -Verb RunAs -ArgumentList $argLine
    exit 0
}

if ($Remove) {
    & schtasks.exe /Delete /TN $taskName /F | Out-Null
    if ($LASTEXITCODE -eq 0) { Write-Host "已取消开机自启。" }
    else { Write-Host "没有找到自启任务，或删除失败（退出码 $LASTEXITCODE）。" }
    exit 0
}

if (-not $Exe) {
    $root = Split-Path -Parent $PSScriptRoot
    $candidate = Join-Path $root "dist\铲屎官\铲屎官.exe"
    if (Test-Path $candidate) { $Exe = $candidate }
    else { $Exe = Join-Path $root "启动铲屎官.bat" }
}
$Exe = (Resolve-Path -LiteralPath $Exe).Path

# ONLOGON：登录即触发；/RL HIGHEST：最高权限运行；/IT：允许与桌面交互（显示窗口与托盘）
$args = @(
    "/Create", "/TN", $taskName,
    "/TR", "`"$Exe`"",
    "/SC", "ONLOGON",
    "/RL", "HIGHEST",
    "/RU", "$env:USERDOMAIN\$env:USERNAME",
    "/IT",
    "/F"
)
& schtasks.exe @args | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Error "注册开机自启失败（退出码 $LASTEXITCODE）。"
    exit 1
}

Write-Host "已注册开机自启：$taskName"
Write-Host "  启动项：$Exe"
Write-Host "  触发时机：用户登录时立即启动，最高权限（不弹 UAC）"
Write-Host "  取消：.\scripts\install_autostart.ps1 -Remove"