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
Write-Host "打包完成：$exe"