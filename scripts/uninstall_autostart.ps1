# 卸载「铲屎官」开机自启任务（等价于 install_autostart.ps1 -Remove）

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
    Start-Process -FilePath $shell -Verb RunAs -ArgumentList "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`""
    exit 0
}

& schtasks.exe /Delete /TN $taskName /F | Out-Null
if ($LASTEXITCODE -eq 0) { Write-Host "已取消开机自启。" }
else { Write-Host "没有找到自启任务，或删除失败（退出码 $LASTEXITCODE）。" }