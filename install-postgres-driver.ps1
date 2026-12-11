$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
$bundledPython = Join-Path $env:USERPROFILE '.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe'
$venvPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (Test-Path -LiteralPath $venvPython) {
    $pythonExe = $venvPython
} elseif (Test-Path -LiteralPath $bundledPython) {
    $pythonExe = $bundledPython
} else {
    $pythonCommand = Get-Command python -ErrorAction SilentlyContinue
    if (-not $pythonCommand) { throw 'Python 3.10+ is required. Install Python or use the bundled DSH Python runtime.' }
    $pythonExe = $pythonCommand.Source
}
& $pythonExe -m pip install -r requirements-postgres.txt
if ($LASTEXITCODE -ne 0) { throw 'Failed to install psycopg 3 into the selected Python runtime.' }
& $pythonExe -c "import psycopg; print('psycopg', psycopg.__version__)"
if ($LASTEXITCODE -ne 0) { throw 'psycopg import check failed.' }
Write-Host "PostgreSQL driver is ready for runtime: $pythonExe" -ForegroundColor Green
