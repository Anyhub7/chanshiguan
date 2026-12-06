# Launch chanshiguan using the project virtual environment.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\python.exe"

if (-not (Test-Path $python)) {
    Write-Error "Virtual environment not found: $python"
    exit 1
}

Set-Location $root
& $python -m chanshiguan @args
exit $LASTEXITCODE