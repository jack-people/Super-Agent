param(
    [string]$Config = "",
    [int]$Port = 8765,
    [string]$StateDir = "log",
    [string]$PostgresService = "postgresql-x64-19",
    [string]$SandboxPython = "",
    [ValidateRange(1, 600)][int]$ServiceTimeout = 120
)

# Compatibility entry point. New callers can use .\run.ps1 -Database postgres.
& (Join-Path $PSScriptRoot 'run.ps1') -Database postgres @PSBoundParameters
exit $LASTEXITCODE
