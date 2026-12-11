param(
    [Parameter(Mandatory=$true)][string]$BackupFile,
    [Parameter(Mandatory=$true)][string]$TargetDatabase,
    [string]$HostName = "127.0.0.1",
    [int]$Port = 8001,
    [string]$Username = "super_agent_app",
    [string]$PgBinDir = "D:\PostgreSQL\19\bin"
)
$ErrorActionPreference = "Stop"

if ($TargetDatabase -notmatch '^[a-z0-9_]+_restore_test$') {
    throw "Safety guard: TargetDatabase must end exactly with '_restore_test'."
}
$BackupFile = (Resolve-Path -LiteralPath $BackupFile).Path
$pgRestore = Join-Path $PgBinDir "pg_restore.exe"
$psql = Join-Path $PgBinDir "psql.exe"
foreach ($tool in @($pgRestore, $psql)) {
    if (-not (Test-Path -LiteralPath $tool)) { throw "PostgreSQL tool not found: $tool" }
}

$archiveList = & $pgRestore --list $BackupFile 2>&1
if ($LASTEXITCODE -ne 0 -or -not $archiveList) { throw "Backup archive is invalid or unreadable." }
$secure = Read-Host "PostgreSQL password for $Username" -AsSecureString
$ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
try {
    $env:PGPASSWORD = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr)
    $env:PGCONNECT_TIMEOUT = "10"
    $typed = Read-Host "To confirm restore, type target database name '$TargetDatabase'"
    if ($typed -cne $TargetDatabase) { throw "Confirmation did not match. Restore cancelled." }

    $objectCount = & $psql -X -w -h $HostName -p $Port -U $Username -d $TargetDatabase -v ON_ERROR_STOP=1 -Atc "SELECT COUNT(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND c.relkind IN ('r','p','v','m','S','f');"
    if ($LASTEXITCODE -ne 0) { throw "Cannot connect to target database '$TargetDatabase'. Create it first and grant ownership to $Username." }
    if ([int]($objectCount.Trim()) -ne 0) { throw "Safety guard: target database is not empty; no restore was performed." }

    & $pgRestore --exit-on-error --single-transaction --no-owner --no-privileges -h $HostName -p $Port -U $Username -d $TargetDatabase $BackupFile
    if ($LASTEXITCODE -ne 0) { throw "pg_restore failed with exit code $LASTEXITCODE" }

    $tables = & $psql -X -w -h $HostName -p $Port -U $Username -d $TargetDatabase -v ON_ERROR_STOP=1 -Atc "SELECT table_name FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE' ORDER BY table_name;"
    if ($LASTEXITCODE -ne 0) { throw "Restore completed but post-restore table verification failed." }
    Write-Host "Restore verification succeeded for $TargetDatabase" -ForegroundColor Green
    $tables
}
finally {
    Remove-Item Env:PGPASSWORD -ErrorAction SilentlyContinue
    Remove-Item Env:PGCONNECT_TIMEOUT -ErrorAction SilentlyContinue
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr)
}
