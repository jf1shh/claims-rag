# One-command tasks on Windows PowerShell: .\run.ps1 check | eval | release vX.Y.Z
# If the execution policy refuses it: powershell -ExecutionPolicy Bypass -File .\run.ps1 eval (or use run.bat).
# Logic is in scripts/tasks.py; this only picks the Python to run it with.
Set-Location -Path $PSScriptRoot
# Windows consoles and redirected output default to cp1252; the scripts print non-ASCII.
$env:PYTHONUTF8 = "1"
$py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    $py = (Get-Command py, python -ErrorAction SilentlyContinue | Select-Object -First 1).Source
    if (-not $py) { Write-Error "no python found"; exit 2 }
}
& $py (Join-Path $PSScriptRoot "scripts\tasks.py") @args
exit $LASTEXITCODE
