param(
    [string]$Config = "",
    [int]$Port = 8765,
    [string]$StateDir = "data",
    [string]$PostgresService = "postgresql-x64-19",
    [string]$SandboxPython = "",
    [ValidateRange(1, 600)][int]$ServiceTimeout = 120
)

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
    if (-not $pythonCommand) { throw 'Python 3.10+ is required.' }
    $pythonExe = $pythonCommand.Source
}
& $pythonExe -c "import psycopg" 2>$null
if ($LASTEXITCODE -ne 0) {
    throw "psycopg 3 is missing. Install it into this Python runtime: & '$pythonExe' -m pip install -r requirements-postgres.txt"
}
$pgBinDir = "D:\PostgreSQL\19\bin"
$psql = Join-Path $pgBinDir "psql.exe"
if (-not (Test-Path -LiteralPath $psql)) {
    $psqlCommand = Get-Command psql -ErrorAction SilentlyContinue
    if (-not $psqlCommand) { throw "psql.exe not found. Set pgBinDir in run-postgres.ps1 or add PostgreSQL 19 bin to PATH." }
    $psql = $psqlCommand.Source
}
$secure = Read-Host "PostgreSQL super_agent_app password" -AsSecureString
$ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
try {
    $env:PGPASSWORD = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr)
    $env:PGCONNECT_TIMEOUT = "5"
    $env:SUPER_AGENT_DATABASE_URL = "postgresql://super_agent_app@127.0.0.1:8001/super_agent"
    . (Join-Path $PSScriptRoot 'scripts\start-services.ps1')
    Start-SuperAgentPostgres -DatabaseUrl $env:SUPER_AGENT_DATABASE_URL -ServiceName $PostgresService -TimeoutSeconds $ServiceTimeout
    & $psql -X -w -h 127.0.0.1 -p 8001 -U super_agent_app -d super_agent -v ON_ERROR_STOP=1 -Atc "SELECT 1;" | Out-Null
    if ($LASTEXITCODE -ne 0) {
        throw "PostgreSQL readiness check failed for 127.0.0.1:8001/super_agent. Check service status, port, database, role and password."
    }
    Write-Host "PostgreSQL readiness check: PASS (127.0.0.1:8001/super_agent)" -ForegroundColor Green
    $env:SUPER_AGENT_DATABASE_URL = "postgresql://super_agent_app@127.0.0.1:8001/super_agent"
    & (Join-Path $PSScriptRoot 'run.ps1') -Config $Config -Port $Port -StateDir $StateDir -PostgresService $PostgresService -SandboxPython $SandboxPython -ServiceTimeout $ServiceTimeout
    exit $LASTEXITCODE
}
finally {
    Remove-Item Env:PGPASSWORD -ErrorAction SilentlyContinue
    Remove-Item Env:PGCONNECT_TIMEOUT -ErrorAction SilentlyContinue
    Remove-Item Env:SUPER_AGENT_DATABASE_URL -ErrorAction SilentlyContinue
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr)
}
