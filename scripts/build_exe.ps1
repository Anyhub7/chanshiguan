# 构建独立 exe（onedir 模式，运行时单进程）
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    Write-Error "未找到虚拟环境：$python"
    exit 1
}

# 1. 生成图标
& $python -c "from chanshiguan.branding import save_ico; save_ico(r'assets\icon.ico')"

# 2. 打包
# 打包会重建 dist\铲屎官，先把运行数据（配置与日志库）搬出来，打完再搬回，
# 否则每次升级都会清掉用户的 config.json 和 chanshiguan.db。
$distApp = Join-Path $root "dist\铲屎官"
$dataDir = Join-Path $distApp "data"
$dataBackup = Join-Path $root "build\_data_backup"
$hasData = Test-Path $dataDir
if ($hasData) {
    if (Test-Path $dataBackup) { Remove-Item $dataBackup -Recurse -Force }
    New-Item -ItemType Directory -Path $dataBackup -Force | Out-Null
    Copy-Item (Join-Path $dataDir "*") $dataBackup -Recurse -Force
    Write-Host "已备份运行数据：$dataBackup"
}

& (Join-Path $root ".venv\Scripts\pyinstaller.exe") `
    --noconfirm --clean --onedir --windowed `
    --name "铲屎官" `
    --icon "assets\icon.ico" `
    --hidden-import "pystray._win32" `
    --collect-submodules "pystray" `
    --distpath "dist" --workpath "build" `
    "gui_entry.py"

if ($LASTEXITCODE -ne 0) {
    Write-Error "打包失败"
    exit 1
}

$exe = Join-Path $root "dist\铲屎官\铲屎官.exe"
if (-not (Test-Path $exe)) {
    Write-Error "未生成 exe：$exe"
    exit 1
}

if ($hasData) {
    New-Item -ItemType Directory -Path $dataDir -Force | Out-Null
    Copy-Item (Join-Path $dataBackup "*") $dataDir -Recurse -Force
    Remove-Item $dataBackup -Recurse -Force
    Write-Host "已还原运行数据：$dataDir"
}

Write-Host "打包完成：$exe"