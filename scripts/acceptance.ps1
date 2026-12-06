# Run unit tests followed by the end-to-end acceptance suite.
$ErrorActionPreference = "Continue"
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\python.exe"

if (-not (Test-Path $python)) {
    Write-Error "Virtual environment not found: $python"
    exit 1
}

Set-Location $root

Write-Host "=== Unit tests ==="
& $python -m unittest discover -s tests -t . -p "test_*.py"
$unitExit = $LASTEXITCODE

Write-Host ""
Write-Host "=== End-to-end acceptance ==="
& $python scripts\acceptance.py
$e2eExit = $LASTEXITCODE

Write-Host ""
Write-Host "unit=$unitExit e2e=$e2eExit"
Write-Host "Report directory: $root\docs"

if ($unitExit -ne 0) { exit 1 }
exit $e2eExit