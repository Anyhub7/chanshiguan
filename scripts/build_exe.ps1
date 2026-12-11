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
    --version-file "assets\version_info.txt" `
    --noupx `
    --hidden-import "pystray._win32" `
    --collect-submodules "pystray" `
    --exclude-module ssl `
    --exclude-module _ssl `
    --exclude-module _hashlib `
    --exclude-module http `
    --exclude-module xmlrpc `
    --exclude-module email `
    --exclude-module unittest `
    --exclude-module pydoc `
    --exclude-module asyncio `
    --exclude-module concurrent `
    --exclude-module multiprocessing `
    --exclude-module lib2to3 `
    --exclude-module distutils `
    --exclude-module setuptools `
    --exclude-module pip `
    --distpath "dist" --workpath "build" `
    "gui_entry.py"

if ($LASTEXITCODE -ne 0) {
    Write-Error "打包失败"
    exit 1
}

# 3. 瘦身：Pillow 只用来画图标 + 出 PNG（内存里），AVIF/WebP/字体渲染插件从不加载。
#    这些 .pyd 是 Pillow 的懒加载插件，删掉不影响 Image.new/ImageDraw/resize/PNG。
$pilDir = Join-Path $root "dist\铲屎官\_internal\PIL"
foreach ($name in @("_avif.cp312-win_amd64.pyd", "_webp.cp312-win_amd64.pyd",
                    "_imagingcms.cp312-win_amd64.pyd", "_imagingft.cp312-win_amd64.pyd")) {
    $file = Join-Path $pilDir $name
    if (Test-Path $file) { Remove-Item $file -Force }
}

# 3b. Tcl/Tk 的演示、本地化消息、时区库运行期用不到，删掉省 1MB 多
foreach ($rel in @("_tcl_data\demos", "_tk_data\demos", "_tcl_data\msgs",
                  "_tk_data\msgs", "_tcl_data\tzdata")) {
    $dir = Join-Path $root ("dist\铲屎官\_internal\" + $rel)
    if (Test-Path $dir) { Remove-Item $dir -Recurse -Force }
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