param(
    [int]$Port = 8765,
    [string]$Config = "",
    [string]$StateDir = "log",
    [string]$PostgresService = "postgresql-x64-19",
    [string]$SandboxPython = "",
    [ValidateRange(1, 600)][int]$ServiceTimeout = 120,
    [ValidateSet("auto", "sqlite", "postgres")][string]$Database = "auto"
)
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
. (Join-Path $PSScriptRoot 'scripts\runtime-python.ps1')
$pythonExe = Get-SuperAgentPython -ProjectRoot $PSScriptRoot
$dependencyConfig = $Config
if (-not $dependencyConfig -and (Test-Path -LiteralPath 'config.local.json')) { $dependencyConfig = 'config.local.json' }
. (Join-Path $PSScriptRoot 'scripts\start-services.ps1')

# Preserve the caller's connection environment, including on failed startup.
$previousUrl = $env:SUPER_AGENT_DATABASE_URL
$previousPassword = $env:PGPASSWORD
$previousTimeout = $env:PGCONNECT_TIMEOUT
$ptr = [IntPtr]::Zero
try {
    if ($Database -eq 'sqlite') {
        $env:SUPER_AGENT_DATABASE_URL = $null
    } elseif ($Database -eq 'postgres') {
        & $pythonExe -c "import psycopg" 2>$null
        if ($LASTEXITCODE -ne 0) {
            throw "psycopg 3 is missing. Run .\install.ps1 -Extras postgres -CurrentRuntime"
        }
        $pgBinDir = "D:\PostgreSQL\19\bin"
        $psql = [IO.Path]::Combine($pgBinDir, "psql.exe")
        if (-not (Test-Path -LiteralPath $psql)) {
            $psqlCommand = Get-Command psql -ErrorAction SilentlyContinue
            if (-not $psqlCommand) { throw "psql.exe not found. Set pgBinDir in run.ps1 or add PostgreSQL 19 bin to PATH." }
            $psql = $psqlCommand.Source
        }
        $secure = Read-Host "PostgreSQL super_agent_app password" -AsSecureString
        $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
        $env:PGPASSWORD = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr)
        $env:PGCONNECT_TIMEOUT = "5"
        $env:SUPER_AGENT_DATABASE_URL = "postgresql://super_agent_app@127.0.0.1:8001/super_agent"
        Start-SuperAgentPostgres -DatabaseUrl $env:SUPER_AGENT_DATABASE_URL -ServiceName $PostgresService -TimeoutSeconds $ServiceTimeout
        & $psql -X -w -h 127.0.0.1 -p 8001 -U super_agent_app -d super_agent -v ON_ERROR_STOP=1 -Atc "SELECT 1;" | Out-Null
        if ($LASTEXITCODE -ne 0) {
            throw "PostgreSQL readiness check failed for 127.0.0.1:8001/super_agent. Check service status, port, database, role and password."
        }
        Write-Host "PostgreSQL readiness check: PASS (127.0.0.1:8001/super_agent)" -ForegroundColor Green
    }
    Start-SuperAgentDependencies -Config $dependencyConfig -PythonExe $pythonExe -StateDir $StateDir -PostgresService $PostgresService -SandboxPython $SandboxPython -TimeoutSeconds $ServiceTimeout
    $arguments = @('-m', 'super_agent', '--port', "$Port", '--state-dir', $StateDir)
    if ($Config) { $arguments += @('--config', $Config) }
    & $pythonExe @arguments
    $result = $LASTEXITCODE
} finally {
    $env:SUPER_AGENT_DATABASE_URL = $previousUrl
    if ($Database -eq 'postgres') {
        $env:PGPASSWORD = $previousPassword
        $env:PGCONNECT_TIMEOUT = $previousTimeout
        if ($ptr -ne [IntPtr]::Zero) { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
    }
}
exit $result
