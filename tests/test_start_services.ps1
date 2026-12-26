$ErrorActionPreference = 'Stop'

class SuperAgentFakeResponse {
    [int]$StatusCode
    SuperAgentFakeResponse([int]$code) { $this.StatusCode = $code }
}
class SuperAgentFakeWebException : System.Exception {
    [object]$Response
    SuperAgentFakeWebException([int]$code) : base("HTTP $code") { $this.Response = [SuperAgentFakeResponse]::new($code) }
}

function Invoke-ServiceTest {
    param([string]$CaseName, [scriptblock]$Body)
    $watch = [Diagnostics.Stopwatch]::StartNew()
    $outcome = 'failed'
    try {
        & $Body
        $outcome = 'passed'
    } finally {
        $watch.Stop()
        if ($env:RUNNER_TEMP) {
            $row = @{ test = $CaseName; status = $outcome; seconds = $watch.Elapsed.TotalSeconds }
            $file = Join-Path $env:RUNNER_TEMP 'sa-services.jsonl'
            [IO.File]::AppendAllText($file, ($row | ConvertTo-Json -Compress) + [Environment]::NewLine)
        }
    }
}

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

    Invoke-ServiceTest 'restart_windows_host' {
        Push-Location -LiteralPath (Join-Path $PSScriptRoot '..')
        try {
            & python -B -m unittest discover -s tests -p test_windows_startup.py
            if ($LASTEXITCODE -ne 0) { throw 'Windows launcher regression failed' }
        } finally { Pop-Location }
    }
    Invoke-ServiceTest 'reject_unknown_host' {
        . $helper
        function Get-Process { [pscustomobject]@{Handle=1; HasExited=$false} }
        function Get-CimInstance { [pscustomobject]@{Name='python.exe'; CommandLine='python -m super_agent_other'} }
        $failed = $false
        try { Get-SuperAgentVerifiedProcess -ProcessId 42 -Module 'super_agent' }
        catch { $failed = $_.Exception.Message -like 'Cannot verify PID 42*' }
        if (-not $failed) { throw 'Do not terminate a different Python module' }
    }
    Invoke-ServiceTest 'reject_unrelated_receiver' {
        . $helper
        function Get-Process { [pscustomobject]@{Handle=1; HasExited=$false} }
        function Get-CimInstance {
            [pscustomobject]@{Name='python.exe'; CommandLine='python -B -m super_agent.adapters.feishu'; ParentProcessId=12}
        }
        $failed = $false
        try { Get-SuperAgentVerifiedProcess -ProcessId 42 -Module 'super_agent.adapters.feishu' -ParentId 11 }
        catch { $failed = $_.Exception.Message -like 'Cannot verify PID 42*' }
        if (-not $failed) { throw 'Do not stop another host receiver' }
    }
    Invoke-ServiceTest 'restart_legacy_host' {
        . $helper
        $script:stopped = @()
        $owners = [pscustomobject]@{host=2147483611; feishu=2147483612}
        function Get-SuperAgentVerifiedProcess {
            param($ProcessId)
            $fake = [pscustomobject]@{Id=$ProcessId; HasExited=$false}
            $fake | Add-Member ScriptMethod Kill { $script:stopped += $this.Id }
            $fake | Add-Member ScriptMethod WaitForExit { return $true }
            $fake | Add-Member ScriptMethod Dispose {}
            $fake
        }
        function Get-SuperAgentStartupOwners {
            if ($script:stopped.Count -eq 0) { return $owners }
            return [pscustomobject]@{host=$null; feishu=$null}
        }
        Stop-SuperAgentHost -Owners $owners -TimeoutSeconds 1
        if (($script:stopped -join ',') -ne '2147483611,2147483612') { throw 'Expected legacy host and receiver to stop' }
    }
    Invoke-ServiceTest 'owner_changed' {
        . $helper
        function Get-SuperAgentVerifiedProcess { return $null }
        function Get-SuperAgentStartupOwners { [pscustomobject]@{host=32; feishu=$null} }
        $failed = $false
        try { Stop-SuperAgentHost -Owners ([pscustomobject]@{host=31; feishu=$null}) -TimeoutSeconds 1 }
        catch { $failed = $_.Exception.Message -like '*ownership changed*' }
        if (-not $failed) { throw 'A replacement process must not be stopped' }
    }
    Invoke-ServiceTest 'reuse_postgres' {
        . $helper
        function Test-SuperAgentTcp { return $true }
        function Start-Service { throw 'Existing PostgreSQL must be reused' }
        Start-SuperAgentPostgres 'postgresql://example@127.0.0.1:8001/example'
    }
    Invoke-ServiceTest 'start_postgres' {
        . $helper
        $script:checks = 0
        $script:starts = 0
        function Test-SuperAgentTcp { $script:checks++; return ($script:checks -gt 1) }
        function Get-Service { return [pscustomobject]@{Status='Stopped'} }
        function Start-Service { $script:starts++ }
        Start-SuperAgentPostgres 'postgresql://example@127.0.0.1:8001/example' -TimeoutSeconds 1
        if ($script:starts -ne 1) { throw 'Stopped PostgreSQL was not started exactly once' }
    }
    Invoke-ServiceTest 'remote_postgres' {
        . $helper
        function Test-SuperAgentTcp { throw 'Remote database connections belong to the database driver' }
        function Start-Service { throw 'Remote database must not start a local service' }
        Start-SuperAgentPostgres 'postgresql://example@db.example.invalid:5432/example'
        Start-SuperAgentPostgres 'postgresql:///example'
        Start-SuperAgentPostgres 'postgresql://127.0.0.1/example?host=db.example.invalid'
        Start-SuperAgentPostgres 'postgresql://one.example.invalid:5432,two.example.invalid:5432/example'
    }
    Invoke-ServiceTest 'keep_fenced_postgres_stopped' {
        . $helper
        function Start-SuperAgentPostgres { throw 'HA controls database startup' }
        $config = Join-Path $testDir 'ha.json'
        Set-Content -LiteralPath $config -Value '{"postgres_ha_system_id":"12345","executor_mode":"simulation"}'
        Start-SuperAgentDependencies -Config $config -PythonExe $stub
    }
    Invoke-ServiceTest 'simulation' {
        . $helper
        function Start-SuperAgentPostgres {}
        function Start-SuperAgentSandbox { throw 'Simulation must not start OpenSandbox' }
        $config = Join-Path $testDir 'simulation.json'
        Set-Content -LiteralPath $config -Value '{"executor_mode":"simulation"}'
        Start-SuperAgentDependencies -Config $config -PythonExe $stub
    }
    Invoke-ServiceTest 'direct_model' {
        . $helper
        $script:directStarted = $false
        function Start-SuperAgentPostgres {}
        function Start-SuperAgentSandbox { $script:directStarted = $true }
        $config = Join-Path $testDir 'direct-model.json'
        Set-Content -LiteralPath $config -Value '{"executor_mode":"direct_model"}'
        Start-SuperAgentDependencies -Config $config -PythonExe $stub
        if (-not $script:directStarted) { throw 'direct_model must start OpenSandbox' }
    }
    Invoke-ServiceTest 'reuse_sandbox' {
        . $helper
        function Start-SuperAgentDocker {}
        function Test-SuperAgentSandbox { return $true }
        function Start-Process { throw 'Healthy OpenSandbox must be reused' }
        Start-SuperAgentSandbox -Settings ([pscustomobject]@{}) -PythonExe $stub -StateDir $testDir
    }
    Invoke-ServiceTest 'docker_hidden' {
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
    Invoke-ServiceTest 'sandbox_hidden' {
        . $helper
        $script:checks = 0
        $script:starts = 0
        function Start-SuperAgentDocker {}
        function Test-SuperAgentSandbox { $script:checks++; return ($script:checks -gt 1) }
        function Test-SuperAgentTcp { return $false }
        function Start-Process {
            param($FilePath, $ArgumentList, $WindowStyle, $WorkingDirectory, $RedirectStandardOutput, $RedirectStandardError, [switch]$PassThru)
            if ($WindowStyle -ne 'Hidden') { throw 'Service window must be hidden' }
            if ($ArgumentList[0] -ne '-I' -or $ArgumentList[1] -notlike '*opensandbox_server_guard.py"') { throw 'Missing pipe guard' }
            $script:starts++
        }
        Start-SuperAgentSandbox -Settings ([pscustomobject]@{}) -PythonExe $stub -SandboxPython $stub -StateDir $testDir -TimeoutSeconds 1
        if ($script:starts -ne 1) { throw 'Missing OpenSandbox was not started exactly once' }
    }
    Invoke-ServiceTest 'readiness_timeout' {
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
    Invoke-ServiceTest 'probe_http_error' {
        . $helper
        function Invoke-WebRequest {
            param($Uri, $Headers, [switch]$UseBasicParsing, $TimeoutSec, $ErrorAction)
            throw [SuperAgentFakeWebException]::new(500)
        }
        if (Test-SuperAgentSandbox 'http://127.0.0.1:8080' 'test-key') { throw 'HTTP 500 must not be reported as ready' }
        if ($script:SuperAgentSandboxProbe.Detail -ne 'HTTP 500') { throw 'HTTP 500 detail was not reported' }
    }
    Invoke-ServiceTest 'probe_timeout' {
        . $helper
        function Invoke-WebRequest {
            param($Uri, $Headers, [switch]$UseBasicParsing, $TimeoutSec, $ErrorAction)
            throw 'request timed out'
        }
        if (Test-SuperAgentSandbox 'http://127.0.0.1:8080' 'test-key') { throw 'Timed out probe must not be reported as ready' }
        if ($script:SuperAgentSandboxProbe.Detail -notlike 'no HTTP response*') { throw 'Probe timeout detail was not reported' }
    }
    Invoke-ServiceTest 'auth_rejection' {
        . $helper
        function Invoke-WebRequest {
            param($Uri, $Headers, [switch]$UseBasicParsing, $TimeoutSec, $ErrorAction)
            throw [SuperAgentFakeWebException]::new(401)
        }
        $rejected = $false
        try { Test-SuperAgentSandbox 'http://127.0.0.1:8080' 'bad-key' }
        catch { $rejected = $_.Exception.Message -like 'OpenSandbox rejected authentication*' }
        if (-not $rejected) { throw 'Rejected authentication must stop startup' }
    }
    Invoke-ServiceTest 'stale_detection' {
        . $helper
        function Get-SuperAgentSandboxPortOwners { return @(11, 22) }
        function Get-CimInstance {
            param($ClassName, $Filter, $ErrorAction)
            if ($Filter -match '11') { return [pscustomobject]@{ ProcessId = 11; Name = 'docker.exe'; CommandLine = 'docker.exe -p 8080:8080 proxy' } }
            if ($Filter -match '22') { return [pscustomobject]@{ ProcessId = 22; Name = 'python.exe'; CommandLine = '"python.exe" -m opensandbox_server.cli --config "C:\Users\example\.sandbox.toml"' } }
            return $null
        }
        $stale = Get-SuperAgentStaleSandboxProcess -Port 8080
        if (-not $stale -or $stale.Id -ne 22) { throw 'Only the OpenSandbox server process may be restarted' }
    }
    Invoke-ServiceTest 'guarded_detection' {
        . $helper
        function Get-SuperAgentSandboxPortOwners { return @(12, 23) }
        function Get-CimInstance {
            param($ClassName, $Filter, $ErrorAction)
            if ($Filter -match '12') { return [pscustomobject]@{ ProcessId = 12; Name = 'python.exe'; CommandLine = 'python -m opensandbox_server_diagnostics' } }
            return [pscustomobject]@{ ProcessId = 23; Name = 'python.exe'; CommandLine = 'python -I "D:\Test Folder\scripts\opensandbox_server_guard.py" --config "C:\Users\example\.sandbox.toml"' }
        }
        $guarded = Get-SuperAgentStaleSandboxProcess -Port 8080
        if (-not $guarded -or $guarded.Id -ne 23) { throw 'Guarded server detection failed' }
    }
    Invoke-ServiceTest 'replace_stale' {
        . $helper
        $script:checks = 0
        $script:starts = 0
        $script:stopped = 0
        $script:listening = $true
        function Start-SuperAgentDocker {}
        function Test-SuperAgentSandbox { $script:checks++; return ($script:checks -gt 1) }
        function Test-SuperAgentTcp { return $script:listening }
        function Get-SuperAgentStaleSandboxProcess { return [pscustomobject]@{ Id = 4242; Name = 'python.exe'; CommandLine = 'opensandbox_server.cli' } }
        function Stop-Process {
            param($Id, [switch]$Force, $ErrorAction)
            if ($Id -ne 4242) { throw 'Wrong process stopped' }
            $script:stopped++
            $script:listening = $false
        }
        function Start-Process {
            param($FilePath, $ArgumentList, $WindowStyle, $WorkingDirectory, $RedirectStandardOutput, $RedirectStandardError, [switch]$PassThru)
            if ($ArgumentList[1] -notlike '*opensandbox_server_guard.py"') { throw 'Missing pipe guard' }
            $script:starts++
        }
        Start-SuperAgentSandbox -Settings ([pscustomobject]@{}) -PythonExe $stub -SandboxPython $stub -StateDir $testDir -TimeoutSeconds 1
        if ($script:stopped -ne 1 -or $script:starts -ne 1) { throw 'Unresponsive OpenSandbox server was not restarted exactly once' }
    }
    Invoke-ServiceTest 'unknown_listener' {
        . $helper
        function Start-SuperAgentDocker {}
        function Test-SuperAgentSandbox {
            $script:SuperAgentSandboxProbe = [pscustomobject]@{ Ready = $false; StatusCode = 500; Detail = 'HTTP 500' }
            return $false
        }
        function Test-SuperAgentTcp { return $true }
        function Get-SuperAgentStaleSandboxProcess { return $null }
        function Stop-Process { throw 'Unrelated listener must not be stopped' }
        function Start-Process { throw 'Unrelated listener must not be replaced' }
        $failed = $false
        try { Start-SuperAgentSandbox -Settings ([pscustomobject]@{}) -PythonExe $stub -SandboxPython $stub -StateDir $testDir -TimeoutSeconds 1 }
        catch {
            $message = $_.Exception.Message
            $failed = ($message -like 'The OpenSandbox port is occupied*') -and ($message -like '*HTTP 500*') -and ($message -like '*not a recognized OpenSandbox server process*')
        }
        if (-not $failed) { throw 'Occupied port with an unknown listener must report the probe detail without stopping it' }
    }
    Invoke-ServiceTest 'stop_denied' {
        . $helper
        function Start-SuperAgentDocker {}
        function Test-SuperAgentSandbox { return $false }
        function Test-SuperAgentTcp { return $true }
        function Get-SuperAgentStaleSandboxProcess { return [pscustomobject]@{ Id = 4242; Name = 'python.exe'; CommandLine = 'opensandbox_server.cli' } }
        function Stop-Process {
            param($Id, [switch]$Force, $ErrorAction)
            throw 'Access denied'
        }
        $failed = $false
        try { Start-SuperAgentSandbox -Settings ([pscustomobject]@{}) -PythonExe $stub -SandboxPython $stub -StateDir $testDir -TimeoutSeconds 1 }
        catch { $failed = $_.Exception.Message -like 'The OpenSandbox API is not ready*PID 4242*could not be stopped*' }
        if (-not $failed) { throw 'Unstoppable stale server must stop startup with its PID' }
    }
    Invoke-ServiceTest 'remote_sandbox' {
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
