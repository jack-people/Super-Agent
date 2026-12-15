$ErrorActionPreference = 'Stop'
$helper = Join-Path $PSScriptRoot '..\scripts\start-services.ps1'
$testDir = Join-Path ([IO.Path]::GetTempPath()) ('sa-service-tests-' + [Guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $testDir
$previousProfile = $env:USERPROFILE
$previousUrl = $env:SUPER_AGENT_DATABASE_URL
try {
    $env:USERPROFILE = $testDir
    Set-Content -LiteralPath (Join-Path $testDir '.sandbox.toml') -Value '[server]'
    $stub = Join-Path $testDir 'server-python.ps1'
    Set-Content -LiteralPath $stub -Value '$global:LASTEXITCODE = 0'

    & {
        . $helper
        function Test-SuperAgentTcp { return $true }
        function Start-Service { throw 'Existing PostgreSQL must be reused' }
        Start-SuperAgentPostgres 'postgresql://example@127.0.0.1:8001/example'
    }
    & {
        . $helper
        $script:checks = 0
        $script:starts = 0
        function Test-SuperAgentTcp { $script:checks++; return ($script:checks -gt 1) }
        function Get-Service { return [pscustomobject]@{Status='Stopped'} }
        function Start-Service { $script:starts++ }
        Start-SuperAgentPostgres 'postgresql://example@127.0.0.1:8001/example' -TimeoutSeconds 1
        if ($script:starts -ne 1) { throw 'Stopped PostgreSQL was not started exactly once' }
    }
    & {
        . $helper
        function Test-SuperAgentTcp { throw 'Remote database connections belong to the database driver' }
        function Start-Service { throw 'Remote database must not start a local service' }
        Start-SuperAgentPostgres 'postgresql://example@db.example.invalid:5432/example'
        Start-SuperAgentPostgres 'postgresql:///example'
        Start-SuperAgentPostgres 'postgresql://127.0.0.1/example?host=db.example.invalid'
        Start-SuperAgentPostgres 'postgresql://one.example.invalid:5432,two.example.invalid:5432/example'
    }
    & {
        . $helper
        function Start-SuperAgentPostgres {}
        function Start-SuperAgentSandbox { throw 'Simulation must not start OpenSandbox' }
        $config = Join-Path $testDir 'simulation.json'
        Set-Content -LiteralPath $config -Value '{"executor_mode":"simulation"}'
        Start-SuperAgentDependencies -Config $config -PythonExe $stub
    }
    & {
        . $helper
        $script:directStarted = $false
        function Start-SuperAgentPostgres {}
        function Start-SuperAgentSandbox { $script:directStarted = $true }
        $config = Join-Path $testDir 'direct-model.json'
        Set-Content -LiteralPath $config -Value '{"executor_mode":"direct_model"}'
        Start-SuperAgentDependencies -Config $config -PythonExe $stub
        if (-not $script:directStarted) { throw 'direct_model must start OpenSandbox' }
    }
    & {
        . $helper
        function Start-SuperAgentDocker {}
        function Test-SuperAgentSandbox { return $true }
        function Start-Process { throw 'Healthy OpenSandbox must be reused' }
        Start-SuperAgentSandbox -Settings ([pscustomobject]@{}) -PythonExe $stub -StateDir $testDir
    }
    & {
        . $helper
        $script:checks = 0
        $script:starts = 0
        function Get-Command { return [pscustomobject]@{Source='docker'} }
        function Test-SuperAgentDocker { $script:checks++; return ($script:checks -gt 1) }
        function Test-Path { return $true }
        function Get-Process { return $null }
        function Start-Process {
            param($FilePath, $WindowStyle, [switch]$PassThru)
            if ($WindowStyle -ne 'Hidden') { throw 'Docker Desktop must launch hidden' }
            $script:starts++
        }
        Start-SuperAgentDocker -TimeoutSeconds 1
        if ($script:starts -ne 1) { throw 'Stopped Docker Desktop was not started exactly once' }
    }
    & {
        . $helper
        $script:checks = 0
        $script:starts = 0
        function Start-SuperAgentDocker {}
        function Test-SuperAgentSandbox { $script:checks++; return ($script:checks -gt 1) }
        function Test-SuperAgentTcp { return $false }
        function Start-Process {
            param($FilePath, $ArgumentList, $WindowStyle, $WorkingDirectory, $RedirectStandardOutput, $RedirectStandardError, [switch]$PassThru)
            if ($WindowStyle -ne 'Hidden') { throw 'Service window must be hidden' }
            if ($ArgumentList -notcontains 'opensandbox_server.cli') { throw 'Wrong server command' }
            $script:starts++
        }
        Start-SuperAgentSandbox -Settings ([pscustomobject]@{}) -PythonExe $stub -SandboxPython $stub -StateDir $testDir -TimeoutSeconds 1
        if ($script:starts -ne 1) { throw 'Missing OpenSandbox was not started exactly once' }
    }
    & {
        . $helper
        function Start-SuperAgentDocker {}
        function Test-SuperAgentSandbox { return $false }
        function Test-SuperAgentTcp { return $false }
        function Start-Process {}
        $failed = $false
        try { Start-SuperAgentSandbox -Settings ([pscustomobject]@{}) -PythonExe $stub -SandboxPython $stub -StateDir $testDir -TimeoutSeconds 0 }
        catch { $failed = $_.Exception.Message -like 'OpenSandbox Server did not become ready*' }
        if (-not $failed) { throw 'Sandbox readiness failure must stop startup' }
    }
    & {
        . $helper
        function Test-SuperAgentSandbox { return $false }
        function Start-SuperAgentDocker { throw 'Remote sandbox must not start Docker' }
        $failed = $false
        try { Start-SuperAgentSandbox -Settings ([pscustomobject]@{opensandbox_domain='https://sandbox.example.invalid'}) -PythonExe $stub -StateDir $testDir }
        catch { $failed = $_.Exception.Message -like 'Remote OpenSandbox*' }
        if (-not $failed) { throw 'Unavailable remote sandbox was not rejected' }
    }
    'PASS service startup: reuse, stopped services, simulation, remote endpoints and hidden launch'
} finally {
    $env:USERPROFILE = $previousProfile
    $env:SUPER_AGENT_DATABASE_URL = $previousUrl
    $resolved = (Resolve-Path -LiteralPath $testDir).Path
    if (-not $resolved.StartsWith([IO.Path]::GetTempPath(), [StringComparison]::OrdinalIgnoreCase)) { throw 'Unexpected test directory' }
    Remove-Item -LiteralPath $resolved -Recurse -Force
}
