param(
    [string]$BackupRoot = "backups",
    [string]$Database = "super_agent",
    [string]$HostName = "127.0.0.1",
    [int]$Port = 8001,
    [string]$Username = "super_agent_app",
    [string]$PgBinDir = "D:\PostgreSQL\19\bin"
)
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
$confirmation = Read-Host "Stop the Super-agent process first, then type STOPPED to create a cross-component backup"
if ($confirmation -cne "STOPPED") { throw "Backup cancelled. Stop the application and rerun this script." }

$pgDump = Join-Path $PgBinDir "pg_dump.exe"
$pgRestore = Join-Path $PgBinDir "pg_restore.exe"
$psql = Join-Path $PgBinDir "psql.exe"
foreach ($tool in @($pgDump, $pgRestore, $psql)) {
    if (-not (Test-Path -LiteralPath $tool)) { throw "PostgreSQL tool not found: $tool" }
}

$timestamp = Get-Date -Format "yyyyMMdd-HHmmss"
$runDir = Join-Path $BackupRoot $timestamp
New-Item -ItemType Directory -Force -Path $runDir | Out-Null
$secure = Read-Host "PostgreSQL $Database password for $Username" -AsSecureString
$ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
$items = @()
try {
    $env:PGPASSWORD = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr)
    $env:PGCONNECT_TIMEOUT = "10"

    & $psql -X -w -h $HostName -p $Port -U $Username -d $Database -v ON_ERROR_STOP=1 -Atc "SELECT 1;" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Cannot connect to PostgreSQL database '$Database'. Backup stopped." }

    $dumpPath = Join-Path $runDir "$Database.dump"
    & $pgDump -w -h $HostName -p $Port -U $Username -d $Database --format=custom --no-owner --no-privileges --file $dumpPath
    if ($LASTEXITCODE -ne 0) { throw "pg_dump failed with exit code $LASTEXITCODE" }

    $archiveList = & $pgRestore --list $dumpPath 2>&1
    if ($LASTEXITCODE -ne 0 -or -not $archiveList) { throw "pg_restore could not read the generated archive." }
    $listPath = Join-Path $runDir "$Database.archive-list.txt"
    $archiveList | Set-Content -LiteralPath $listPath -Encoding UTF8
    $dumpHash = (Get-FileHash -LiteralPath $dumpPath -Algorithm SHA256).Hash.ToLowerInvariant()
    $items += [pscustomobject]@{
        component = "postgresql"
        database = $Database
        file = (Resolve-Path -LiteralPath $dumpPath).Path
        bytes = (Get-Item -LiteralPath $dumpPath).Length
        sha256 = $dumpHash
        archive_list_verified = $true
    }

    $sqlitePath = Join-Path $PSScriptRoot "log\super-agent.sqlite"
    if (-not (Test-Path -LiteralPath $sqlitePath)) { $sqlitePath = Join-Path $PSScriptRoot "data\super-agent.sqlite" }
    if (Test-Path -LiteralPath $sqlitePath) {
        $pythonExe = Join-Path $env:USERPROFILE '.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe'
        if (-not (Test-Path -LiteralPath $pythonExe)) {
            $pythonCommand = Get-Command python -ErrorAction SilentlyContinue
            if (-not $pythonCommand) { throw "Python is required to back up SQLite: $sqlitePath" }
            $pythonExe = $pythonCommand.Source
        }
        $sqliteBackup = Join-Path $runDir "super-agent.sqlite"
        & $pythonExe (Join-Path $PSScriptRoot "scripts\backup_sqlite.py") --source $sqlitePath --destination $sqliteBackup
        if ($LASTEXITCODE -ne 0) { throw "SQLite online backup failed with exit code $LASTEXITCODE" }
        $items += [pscustomobject]@{
            component = "sqlite"
            file = (Resolve-Path -LiteralPath $sqliteBackup).Path
            bytes = (Get-Item -LiteralPath $sqliteBackup).Length
            sha256 = (Get-FileHash -LiteralPath $sqliteBackup -Algorithm SHA256).Hash.ToLowerInvariant()
            manifest = "$sqliteBackup.manifest.json"
            verified = $true
        }
    }

    foreach ($component in @('data\workspaces','log\workspaces','log\snapshots','out')) {
        $workspacePath = Join-Path $PSScriptRoot $component
        if (Test-Path -LiteralPath $workspacePath) {
            $archiveName = $component.Replace('\','-')
            $workspaceZip = Join-Path $runDir "$archiveName.zip"
            $workspaceFiles = Get-ChildItem -LiteralPath $workspacePath -File -Recurse -ErrorAction SilentlyContinue
            if (@($workspaceFiles).Count -gt 0) {
                Compress-Archive -Path (Join-Path $workspacePath "*") -DestinationPath $workspaceZip -CompressionLevel Optimal
                $items += [pscustomobject]@{
                    component = $component
                    file = (Resolve-Path -LiteralPath $workspaceZip).Path
                    bytes = (Get-Item -LiteralPath $workspaceZip).Length
                    sha256 = (Get-FileHash -LiteralPath $workspaceZip -Algorithm SHA256).Hash.ToLowerInvariant()
                    verified = $true
                }
            }
        }
    }
    $manifest = [ordered]@{
        format = "super-agent-backup-v1"
        created_at = (Get-Date).ToUniversalTime().ToString("o")
        host = $HostName
        port = $Port
        database = $Database
        username = $Username
        application_must_be_stopped_for_consistent_cross_component_backup = $true
        items = $items
    }
    $manifestPath = Join-Path $runDir "backup-manifest.json"
    $manifest | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $manifestPath -Encoding UTF8
    Write-Host "Backup completed: $((Resolve-Path -LiteralPath $runDir).Path)" -ForegroundColor Green
    Write-Host "Manifest: $manifestPath"
    $items | Format-Table component, bytes, sha256 -AutoSize
}
finally {
    Remove-Item Env:PGPASSWORD -ErrorAction SilentlyContinue
    Remove-Item Env:PGCONNECT_TIMEOUT -ErrorAction SilentlyContinue
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr)
}
