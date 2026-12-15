function Get-SuperAgentPython {
    param([Parameter(Mandatory=$true)][string]$ProjectRoot)
    $venv = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
    $bundled = Join-Path $env:USERPROFILE '.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe'
    foreach ($candidate in @($venv, $bundled)) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
    }
    $command = Get-Command python -ErrorAction SilentlyContinue
    if (-not $command) { throw 'Install Python 3.10+ and enable its PATH option.' }
    return $command.Source
}
