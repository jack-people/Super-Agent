param(
    [int]$Port = 8765,
    [string]$Config = "",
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
    if (-not $pythonCommand) { throw 'Python 3.10+ is required. Install Python or use the bundled DSH Python runtime.' }
    $pythonExe = $pythonCommand.Source
}
$dependencyConfig = $Config
if (-not $dependencyConfig -and (Test-Path -LiteralPath 'config.local.json')) { $dependencyConfig = 'config.local.json' }
. (Join-Path $PSScriptRoot 'scripts\start-services.ps1')
Start-SuperAgentDependencies -Config $dependencyConfig -PythonExe $pythonExe -StateDir $StateDir -PostgresService $PostgresService -SandboxPython $SandboxPython -TimeoutSeconds $ServiceTimeout
$arguments = @('-m', 'super_agent', '--port', "$Port", '--state-dir', $StateDir)
if ($Config) { $arguments += @('--config', $Config) }
& $pythonExe @arguments
exit $LASTEXITCODE
