# 安装 / 升级铲屎官到固定安装目录
#
# 用法（管理员 PowerShell）：
#   & .\scripts\install.ps1              # 安装并启动
#   & .\scripts\install.ps1 -NoStart     # 只安装，不启动
#   & .\scripts\install.ps1 -SkipTask    # 不动计划任务
#
# 升级规则：
#   * exe 与 _internal 直接覆盖（覆盖前先结束正在运行的旧实例）；
#   * data\config.json 只补新增字段，用户改过的值一律保留，不覆盖；
#   * data\chanshiguan.db 原样保留，历史日志不因升级丢失。
param(
    [string]$Target = 'D:\Program Files\铲屎官',
    [switch]$NoStart,
    [switch]$SkipTask
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$source = Join-Path $root 'dist\铲屎官'
$sourceExe = Join-Path $source '铲屎官.exe'

if (-not (Test-Path $sourceExe)) {
    Write-Error "未找到打包产物：$sourceExe（请先运行 scripts\build_exe.ps1）"
    exit 1
}

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$isAdmin = (New-Object Security.Principal.WindowsPrincipal($identity)).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Error '需要管理员权限：请以管理员身份打开 PowerShell 后重新运行本脚本。'
    exit 1
}

$targetExe = Join-Path $Target '铲屎官.exe'
$targetData = Join-Path $Target 'data'
$sourceData = Join-Path $source 'data'

# 1. 结束正在运行的实例（只处理路径匹配的，不动别的程序）
$running = Get-Process -Name '铲屎官' -ErrorAction SilentlyContinue | Where-Object {
    try {
        $path = $_.Path
    } catch {
        $path = $null
    }
    if ($path) {
        $path -eq $targetExe -or $path -eq $sourceExe
    } else {
        # 提权进程在非提权会话里读不到 Path：同名进程只可能是我们自己，照样结束，
        # 否则升级后旧版本进程还活着，单实例互斥量会把新版本挡在门外。
        $true
    }
}
if ($running) {
    $running | Stop-Process -Force
    Start-Sleep -Milliseconds 800
    Write-Host ("已结束旧实例：" + (($running | ForEach-Object { $_.Id }) -join ', '))
}

# 2. 首次安装：把打包目录里的默认配置带过去；已有 data 一律不动
New-Item -ItemType Directory -Path $Target -Force | Out-Null
if (-not (Test-Path $targetData) -and (Test-Path $sourceData)) {
    Copy-Item $sourceData $targetData -Recurse -Force
    Write-Host "已初始化数据目录：$targetData"
}

# 3. 覆盖程序文件（排除 data，数据目录永不参与镜像同步）
# 排除项用**源端**路径：目标端路径含中文，提权子进程按路径传参时可能被
# 按 ANSI 处理而匹配不上，从而把镜像连 data 一起推过去（1.8.7 之前踩过）。
#
# 另外两道保险：升级前把整个 data 目录复制一份到 build\，同步完逐项核对
# 配置哈希，一旦被动过立刻用副本还原并报错退出——用户的规则绝不能被覆盖。
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$dataGuard = Join-Path $root ("build\data_升级前_$stamp")
if (Test-Path $targetData) {
    Copy-Item $targetData $dataGuard -Recurse -Force
    Write-Host "数据目录已备份：$dataGuard"
}
$cfgPath = Join-Path $targetData 'config.json'
$cfgHashBefore = if (Test-Path $cfgPath) { (Get-FileHash $cfgPath).Hash } else { $null }

$rcArgs = @(
    $source, $Target, '/MIR', '/XD', $sourceData, $targetData,
    '/NFL', '/NDL', '/NJH', '/NJS', '/NP'
)
& robocopy @rcArgs | Out-Null
if ($LASTEXITCODE -ge 8) {
    Write-Error "复制程序文件失败，robocopy 退出码 $LASTEXITCODE"
    exit 1
}

$cfgHashAfter = if (Test-Path $cfgPath) { (Get-FileHash $cfgPath).Hash } else { $null }
$dbOk = Test-Path (Join-Path $targetData 'chanshiguan.db')
if (($cfgHashBefore -and $cfgHashBefore -ne $cfgHashAfter) -or (-not $dbOk)) {
    Copy-Item $dataGuard $targetData -Recurse -Force
    Write-Error "镜像同步动到了 data 目录，已用 $dataGuard 整体还原；请检查 /XD 参数"
    exit 1
}
Write-Host "程序文件已更新：$targetExe（data 未被动过）"

# 4. 配置升级：只补新增字段，不覆盖用户值
$cfgPath = Join-Path $targetData 'config.json'
$python = Join-Path $root '.venv\Scripts\python.exe'
if (Test-Path $python) {
    Push-Location $root
    try {
        & $python -m chanshiguan.config --upgrade $cfgPath
    } finally {
        Pop-Location
    }
} elseif (Test-Path $cfgPath) {
    Write-Host '未找到 .venv，跳过配置字段补齐；现有配置保持不变'
}

# 5. 计划任务：登录时以最高权限启动（替换旧任务，避免指向旧版本路径）
if (-not $SkipTask) {
    $userId = "$env:USERDOMAIN\$env:USERNAME"
    $action = New-ScheduledTaskAction -Execute $targetExe -WorkingDirectory $Target
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $userId
    $taskPrincipal = New-ScheduledTaskPrincipal -UserId $userId -LogonType Interactive -RunLevel Highest
    $settings = New-ScheduledTaskSettingsSet `
        -MultipleInstances IgnoreNew `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -StartWhenAvailable
    Register-ScheduledTask -TaskName '铲屎官' `
        -Action $action -Trigger $trigger -Principal $taskPrincipal `
        -Settings $settings -Force | Out-Null
    Write-Host "计划任务「铲屎官」已更新：登录时以最高权限启动（$targetExe）"
}

# 6. 启动
if (-not $NoStart) {
    Start-Process -FilePath $targetExe -WorkingDirectory $Target
    Write-Host '铲屎官已启动'
}

Write-Host "安装目录：$Target"
