param(
    [int]$Port = 8765,
    [string]$Config = "",
    [string]$StateDir = "log",
    [string]$PostgresService = "postgresql-x64-19",
    [string]$SandboxPython = "",
    [ValidateRange(1, 600)][int]$ServiceTimeout = 120,
    [ValidateSet("postgres", "sqlite")][string]$Database = "postgres",
    [ValidateSet("all", "control-plane", "api", "coordinator", "worker", "consumer")][string]$Role,
    [ValidateRange(0, 65535)][int]$ApiV1Port,
    [switch]$InitializeDb,
    [switch]$Standby,
    [ValidateSet("auto", "fastapi", "legacy")][string]$WebBackend
)
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

function Import-SuperAgentEnvFile {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return }
    foreach ($line in Get-Content -LiteralPath $Path) {
        $entry = $line.Trim()
        if (-not $entry -or $entry.StartsWith('#')) { continue }
        if ($entry -notmatch '^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$') { continue }
        $name = $Matches[1]
        $value = $Matches[2].Trim()
        if ($value.Length -ge 2 -and (($value.StartsWith('"') -and $value.EndsWith('"')) -or ($value.StartsWith("'") -and $value.EndsWith("'")))) {
            $value = $value.Substring(1, $value.Length - 2)
        }
        if (-not [Environment]::GetEnvironmentVariable($name, 'Process')) {
            [Environment]::SetEnvironmentVariable($name, $value, 'Process')
        }
    }
}

# Secrets come from the caller environment or the git-ignored .env.local / .env files.
Import-SuperAgentEnvFile '.env.local'
Import-SuperAgentEnvFile '.env'

. (Join-Path $PSScriptRoot 'scripts\runtime-python.ps1')
$pythonExe = Get-SuperAgentPython -ProjectRoot $PSScriptRoot
$dependencyConfig = $Config
if (-not $dependencyConfig -and (Test-Path -LiteralPath 'config.local.json')) { $dependencyConfig = 'config.local.json' }
. (Join-Path $PSScriptRoot 'scripts\start-services.ps1')
$arguments = @('-m', 'super_agent', '--port', "$Port", '--state-dir', $StateDir)
if ($Config) { $arguments += @('--config', $Config) }
if ($Role) { $arguments += @('--role', $Role) }
if ($PSBoundParameters.ContainsKey('ApiV1Port')) { $arguments += @('--api-v1-port', "$ApiV1Port") }
if ($InitializeDb) { $arguments += '--initialize-db' }
if ($Standby) { $arguments += '--standby' }
$effectiveRole = $Role
$managedHA = $false
if ($dependencyConfig) {
    $settings = Get-Content -LiteralPath $dependencyConfig -Raw -Encoding UTF8 | ConvertFrom-Json
    if (!$effectiveRole) { $effectiveRole = $settings.runtime_role }
    $managedHA = [bool]($settings.postgres_ha_system_id -or $settings.postgres_ha_standby)
}
if ($WebBackend) { $arguments += @('--web-backend', $WebBackend) }

# Preserve the caller's connection environment, including on failed startup.
$previousUrl = $env:SUPER_AGENT_DATABASE_URL
$previousPassword = $env:PGPASSWORD
$previousTimeout = $env:PGCONNECT_TIMEOUT
try {
    $owners = $null
    if ($managedHA) {
        if ($Database -ne 'postgres' -or -not $env:SUPER_AGENT_DATABASE_URL) {
            throw 'PostgreSQL HA requires an explicit SUPER_AGENT_DATABASE_URL.'
        }
        # Let libpq parse multiple hosts. Never restart a fenced database,
        # echo its address or pass connection credentials on the command line.
        if (-not $InitializeDb) {
            & $pythonExe -B -m super_agent.postgres_ha primary --config $dependencyConfig | Out-Null
            if ($LASTEXITCODE -ne 0) { throw 'PostgreSQL HA preflight failed. Check replication and ledger.' }
        }
    } elseif ($Database -eq 'sqlite') {
        $env:SUPER_AGENT_DATABASE_URL = $null
    } else {
        & $pythonExe -c "import psycopg, psycopg_pool" 2>$null
        if ($LASTEXITCODE -ne 0) {
            throw "psycopg 3 or psycopg-pool is missing. Run .\install.ps1 -Extras postgres -CurrentRuntime"
        }
        $databaseUrl = if ($env:SUPER_AGENT_DATABASE_URL) { $env:SUPER_AGENT_DATABASE_URL } else { "postgresql://super_agent_app@127.0.0.1:8001/super_agent" }
        try { $address = [Uri]$databaseUrl } catch { throw "SUPER_AGENT_DATABASE_URL is not a valid PostgreSQL URL." }
        if ($address.Scheme -notin @('postgres', 'postgresql') -or -not $address.Host) {
            throw "SUPER_AGENT_DATABASE_URL must be a postgresql:// URL with a host."
        }
        if (-not $address.UserInfo.Contains(':') -and -not $env:PGPASSWORD) {
            throw "PostgreSQL password is missing. Set PGPASSWORD in the environment or in .env.local before running this script."
        }
        $target = "$($address.Host):$(if ($address.Port -gt 0) { $address.Port } else { 5432 })$($address.AbsolutePath)"
        $env:PGCONNECT_TIMEOUT = "5"
        $env:SUPER_AGENT_DATABASE_URL = $databaseUrl
        Start-SuperAgentPostgres -DatabaseUrl $databaseUrl -ServiceName $PostgresService -TimeoutSeconds $ServiceTimeout
        $pgBinDir = "D:\PostgreSQL\19\bin"
        $psql = [IO.Path]::Combine($pgBinDir, "psql.exe")
        if (-not (Test-Path -LiteralPath $psql)) {
            $psqlCommand = Get-Command psql -ErrorAction SilentlyContinue
            if (-not $psqlCommand) { throw "psql.exe not found. Install PostgreSQL 19 or add its bin directory to PATH." }
            $psql = $psqlCommand.Source
        }
        & $psql -X -w -d $databaseUrl -v ON_ERROR_STOP=1 -Atc "SELECT 1;" | Out-Null
        if ($LASTEXITCODE -ne 0) {
            throw "PostgreSQL readiness check failed for $target. Check service status, port, database, role and password."
        }
        Write-Host "PostgreSQL readiness check: PASS ($target)" -ForegroundColor Green
    }
    if (-not $InitializeDb -and [Environment]::OSVersion.Platform -eq 'Win32NT') {
        $owners = Get-SuperAgentStartupOwners -PythonExe $pythonExe -LaunchArgs $arguments -Prepare
    }
    if (-not $InitializeDb -and $effectiveRole -notin @('api', 'consumer')) {
        Start-SuperAgentDependencies -Config $dependencyConfig -PythonExe $pythonExe -StateDir $StateDir -PostgresService $PostgresService -SandboxPython $SandboxPython -TimeoutSeconds $ServiceTimeout
    }
    # Keep the existing host running until the replacement's dependencies are ready.
    if ($owners.host -or $owners.feishu) {
        Stop-SuperAgentHost -Owners $owners -PythonExe $pythonExe -LaunchArgs $arguments -TimeoutSeconds $ServiceTimeout
    }
    & $pythonExe @arguments
    $result = $LASTEXITCODE
} finally {
    $env:SUPER_AGENT_DATABASE_URL = $previousUrl
    $env:PGPASSWORD = $previousPassword
    $env:PGCONNECT_TIMEOUT = $previousTimeout
}
exit $result
