# One-command tasks on Windows PowerShell: .\run.ps1 check | eval | release vX.Y.Z
# Logic is in scripts/tasks.py; this only picks the Python to run it with.
Set-Location -Path $PSScriptRoot
$py = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    $py = (Get-Command py, python -ErrorAction SilentlyContinue | Select-Object -First 1).Source
    if (-not $py) { Write-Error "no python found"; exit 2 }
}
& $py (Join-Path $PSScriptRoot "scripts\tasks.py") @args
exit $LASTEXITCODE
