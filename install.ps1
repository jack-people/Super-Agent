param(
    [string]$Extras = "",
    [switch]$CurrentRuntime
)
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
if ($Extras -and $Extras -notmatch '^(postgres|feishu|opensandbox|dev)(,(postgres|feishu|opensandbox|dev))*$') {
    throw 'Extras must be a comma-separated list of postgres, feishu, opensandbox, dev.'
}
if ($CurrentRuntime) {
    . (Join-Path $PSScriptRoot 'scripts\runtime-python.ps1')
    $pythonExe = Get-SuperAgentPython -ProjectRoot $PSScriptRoot
} else {
    $pythonCommand = Get-Command python -ErrorAction SilentlyContinue
    if (-not $pythonCommand) { throw 'Install Python 3.10+ and enable its PATH option, then rerun this script.' }
    & $pythonCommand.Source -c "import sys; assert sys.version_info >= (3, 10), 'Python 3.10+ is required'"
    if ($LASTEXITCODE -ne 0) { throw 'Python 3.10+ is required.' }
    & $pythonCommand.Source -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw 'Virtual environment creation failed.' }
    $pythonExe = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
}
$target = if ($Extras) { ".[$Extras]" } else { "." }
& $pythonExe -m pip install $target
if ($LASTEXITCODE -ne 0) { throw 'Installation failed. Check the pip output and network connection.' }
& $pythonExe -c "from super_agent.web_api.host import WebServer"
if ($LASTEXITCODE -ne 0) { throw 'FastAPI startup dependencies are unavailable.' }
& $pythonExe (Join-Path $PSScriptRoot 'scripts\install_push_guard.py') --auto --repo $PSScriptRoot
if ($LASTEXITCODE -ne 0) { throw 'Application installed, but the push guard could not be enabled. Check existing Git hooks and docs/push-security.md before pushing.' }
Write-Host 'Installed. Start with .\run.ps1, then open the Dashboard link printed in the terminal.'
