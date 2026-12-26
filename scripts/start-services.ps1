# Dependency preparation shared by the Windows launchers.
function Get-SuperAgentStartupOwners {
    param([string]$PythonExe, [string[]]$LaunchArgs, [switch]$Prepare)
    $phase = if ($Prepare) { 'prepare' } else { 'recheck' }
    $json = & $PythonExe @LaunchArgs --windows-startup-check $phase
    if ($LASTEXITCODE -ne 0 -or -not $json) {
        throw 'Super-Agent startup check failed. Check the state directory, port and configuration above.'
    }
    return ($json | ConvertFrom-Json -ErrorAction Stop)
}

function Get-SuperAgentVerifiedProcess {
    param([int]$ProcessId, [string]$Module, [int]$ParentId = 0)
    $process = Get-Process -Id $ProcessId -ErrorAction SilentlyContinue
    if (-not $process) { return $null }
    # Hold a handle across verification and shutdown so a reused PID cannot be targeted.
    $null = $process.Handle
    $info = Get-CimInstance Win32_Process -Filter "ProcessId = $ProcessId" -ErrorAction Stop
    $pattern = '^\s*(?:"[^"]+"|\S+)\s+(?:-[BuEOsI]+\s+)*-m\s+"?' + [regex]::Escape($Module) + '"?(?:\s|$)'
    if ($process.HasExited) { return $null }
    if ($info.Name -notmatch '^pythonw?(?:3(?:\.\d+)?)?\.exe$' -or $info.CommandLine -notmatch $pattern -or
        ($ParentId -and $info.ParentProcessId -ne $ParentId)) {
        throw "Cannot verify PID $ProcessId as $Module for this state directory. No process was stopped."
    }
    if ($Module -eq 'super_agent.adapters.feishu' -and -not $ParentId -and
        (Get-Process -Id $info.ParentProcessId -ErrorAction SilentlyContinue)) {
        throw "Feishu receiver PID $ProcessId has a different live parent. Stop that host first."
    }
    return $process
}

function Stop-SuperAgentHost {
    param([object]$Owners, [string]$PythonExe, [string[]]$LaunchArgs, [int]$TimeoutSeconds)
    $main = $receiver = $signal = $null
    try {
        if ($Owners.host) {
            $main = Get-SuperAgentVerifiedProcess -ProcessId $Owners.host -Module 'super_agent'
        }
        if ($Owners.feishu) {
            $receiver = Get-SuperAgentVerifiedProcess -ProcessId $Owners.feishu -Module 'super_agent.adapters.feishu' -ParentId $Owners.host
        }
        $current = Get-SuperAgentStartupOwners -PythonExe $PythonExe -LaunchArgs $LaunchArgs
        if (($current.host -and ($current.host -ne $Owners.host -or -not $main)) -or
            ($current.feishu -and ($current.feishu -ne $Owners.feishu -or -not $receiver))) {
            throw 'Super-Agent state ownership changed during startup. Retry the launcher.'
        }
        if ($current.host -and -not $main.HasExited) {
            Write-Host "Restarting Super-Agent (PID $($main.Id))..."
            if ([Threading.EventWaitHandle]::TryOpenExisting("Local\SuperAgent.Stop.$($main.Id)", [ref]$signal)) {
                $null = $signal.Set()
            } else {
                # Hosts predating the local stop event cannot drain on Windows.
                Write-Warning 'Stopping the verified legacy host without graceful shutdown.'
                $main.Kill()
            }
            if (-not $main.WaitForExit($TimeoutSeconds * 1000)) {
                throw "Super-Agent PID $($main.Id) is still shutting down. Wait for active work to finish and retry."
            }
        }
        if ($current.feishu -and -not $receiver.HasExited) {
            Write-Host "Stopping the previous Feishu receiver (PID $($receiver.Id))..."
            $receiver.Kill()
            if (-not $receiver.WaitForExit($TimeoutSeconds * 1000)) {
                throw "Feishu receiver PID $($receiver.Id) is still running. Check it before retrying."
            }
        }
        $remaining = Get-SuperAgentStartupOwners -PythonExe $PythonExe -LaunchArgs $LaunchArgs
        if ($remaining.host -or $remaining.feishu) {
            throw 'The state directory is still in use. No second instance was launched.'
        }
    } finally {
        if ($signal) { $signal.Dispose() }
        if ($receiver) { $receiver.Dispose() }
        if ($main) { $main.Dispose() }
    }
}

function Test-SuperAgentTcp {
    param([string]$HostName, [int]$Port)
    $client = [System.Net.Sockets.TcpClient]::new()
    try {
        $connection = $client.ConnectAsync($HostName, $Port)
        return ($connection.Wait(1000) -and $client.Connected)
    } catch { return $false }
    finally { $client.Dispose() }
}

function Wait-SuperAgentTcp {
    param([string]$HostName, [int]$Port, [int]$TimeoutSeconds)
    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    do {
        if (Test-SuperAgentTcp $HostName $Port) { return }
        Start-Sleep -Seconds 1
    } while ([DateTime]::UtcNow -lt $deadline)
    throw "Service at the configured host and port did not become ready. Check its configuration and logs."
}

function Start-SuperAgentPostgres {
    param([string]$DatabaseUrl, [string]$ServiceName = 'postgresql-x64-19', [int]$TimeoutSeconds = 120)
    if (-not $DatabaseUrl) { return }
    # Let the database driver validate remote, hostless and multi-host DSNs.
    # Only manage an unambiguous local Windows service here.
    try { $address = [Uri]$DatabaseUrl } catch { return }
    if ($address.Scheme -notin @('postgres', 'postgresql') -or
        -not $address.Host -or -not $address.IsLoopback -or
        $address.Query -match '(?i)[?&]host(?:addr)?=') { return }
    $port = if ($address.Port -gt 0) { $address.Port } else { 5432 }
    if (Test-SuperAgentTcp $address.Host $port) { return }
    $service = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
    if (-not $service) { throw "PostgreSQL service '$ServiceName' was not found. Set -PostgresService to the installed service name." }
    if ($service.Status -ne 'Running') {
        Write-Host "Starting PostgreSQL service '$ServiceName'..."
        try { Start-Service -Name $ServiceName -ErrorAction Stop }
        catch { throw "Cannot start PostgreSQL service '$ServiceName'. Run the launcher with Windows service-management permission." }
    }
    Wait-SuperAgentTcp $address.Host $port $TimeoutSeconds
    Write-Host 'PostgreSQL listener is ready.' -ForegroundColor Green
}

function Test-SuperAgentDocker {
    param([string]$DockerExe)
    try {
        $null = & $DockerExe info --format '{{.ServerVersion}}' 2>$null
        return ($LASTEXITCODE -eq 0)
    } catch { return $false }
}

function Start-SuperAgentDocker {
    param([int]$TimeoutSeconds = 120)
    $dockerCommand = Get-Command docker -ErrorAction SilentlyContinue
    if (-not $dockerCommand) { throw 'Docker is required for local OpenSandbox. Install Docker Desktop first.' }
    $dockerExe = $dockerCommand.Source
    if (Test-SuperAgentDocker $dockerExe) { return }
    $desktop = Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'
    if (-not (Test-Path -LiteralPath $desktop)) { throw 'Docker Engine is unavailable. Start the installed Docker service and retry.' }
    if (-not (Get-Process -Name 'Docker Desktop' -ErrorAction SilentlyContinue)) {
        Write-Host 'Starting Docker Desktop...'
        $null = Start-Process -FilePath $desktop -WindowStyle Hidden -PassThru
    }
    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    do {
        if (Test-SuperAgentDocker $dockerExe) { return }
        Start-Sleep -Seconds 2
    } while ([DateTime]::UtcNow -lt $deadline)
    throw 'Docker Engine did not become ready. Check Docker Desktop before starting Super-Agent.'
}

function Invoke-SuperAgentSandboxProbe {
    param([string]$Domain, [string]$ApiKey)
    $headers = @{}
    if ($ApiKey) { $headers['OPEN-SANDBOX-API-KEY'] = $ApiKey }
    try {
        $response = Invoke-WebRequest -Uri ($Domain.TrimEnd('/') + '/sandboxes') -Headers $headers -UseBasicParsing -TimeoutSec 3 -ErrorAction Stop
        return [pscustomobject]@{ Ready = ($response.StatusCode -eq 200); StatusCode = [int]$response.StatusCode; Detail = '' }
    } catch {
        $status = 0
        if ($_.Exception.Response) {
            try { $status = [int]$_.Exception.Response.StatusCode } catch { $status = 0 }
        }
        if ($status -in @(401, 403)) {
            throw 'OpenSandbox rejected authentication. Check the configured API key environment variable and server configuration.'
        }
        $detail = if ($status) { "HTTP $status" } else { 'no HTTP response (request timed out or connection failed)' }
        return [pscustomobject]@{ Ready = $false; StatusCode = $status; Detail = $detail }
    }
}

function Test-SuperAgentSandbox {
    param([string]$Domain, [string]$ApiKey)
    $script:SuperAgentSandboxProbe = Invoke-SuperAgentSandboxProbe $Domain $ApiKey
    return [bool]$script:SuperAgentSandboxProbe.Ready
}

function Get-SuperAgentSandboxPortOwners {
    param([int]$Port)
    if (-not (Get-Command Get-NetTCPConnection -ErrorAction SilentlyContinue)) { return @() }
    try {
        $connections = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
    } catch { return @() }
    return @($connections | ForEach-Object { [int]$_.OwningProcess } | Sort-Object -Unique)
}

function Get-SuperAgentStaleSandboxProcess {
    param([int]$Port)
    foreach ($owner in (Get-SuperAgentSandboxPortOwners -Port $Port)) {
        if ($owner -le 0) { continue }
        $process = Get-CimInstance Win32_Process -Filter "ProcessId = $owner" -ErrorAction SilentlyContinue
        if (-not $process) { continue }
        $commandLine = [string]$process.CommandLine
        if ($commandLine -match '(?i)(?:-m\s+opensandbox_server\.cli\b|[\\/]opensandbox_server_guard\.py["\s])') {
            return [pscustomobject]@{ Id = [int]$process.ProcessId; Name = [string]$process.Name; CommandLine = $commandLine }
        }
    }
    return $null
}

function Start-SuperAgentSandbox {
    param(
        [object]$Settings, [string]$PythonExe, [string]$StateDir,
        [string]$SandboxPython = '', [int]$TimeoutSeconds = 120
    )
    $domain = if ($Settings.opensandbox_domain) { [string]$Settings.opensandbox_domain } else { 'http://127.0.0.1:8080' }
    try { $address = [Uri]$domain } catch { throw 'Invalid OpenSandbox service address.' }
    if ($address.Scheme -notin @('http', 'https') -or -not $address.Host -or $address.UserInfo) {
        throw 'OpenSandbox requires an HTTP(S) service address without embedded credentials.'
    }
    $keyName = if ($Settings.opensandbox_api_key_env) { [string]$Settings.opensandbox_api_key_env } else { 'OPEN_SANDBOX_API_KEY' }
    $apiKey = [Environment]::GetEnvironmentVariable($keyName, 'Process')
    if (-not $apiKey) {
        $apiKey = [Environment]::GetEnvironmentVariable($keyName, 'User')
        if ($apiKey) { [Environment]::SetEnvironmentVariable($keyName, $apiKey, 'Process') }
    }
    if ($address.IsLoopback) { Start-SuperAgentDocker -TimeoutSeconds $TimeoutSeconds }
    $script:SuperAgentSandboxProbe = $null
    if (Test-SuperAgentSandbox $domain $apiKey) { return }
    $probeDetail = ''
    if ($script:SuperAgentSandboxProbe -and $script:SuperAgentSandboxProbe.Detail) { $probeDetail = [string]$script:SuperAgentSandboxProbe.Detail }
    if (-not $address.IsLoopback) { throw 'Remote OpenSandbox is unavailable. Check the remote service and network.' }
    $port = if ($address.Port -gt 0) { $address.Port } else { 80 }
    if (Test-SuperAgentTcp $address.Host $port) {
        $detail = if ($probeDetail) { " (API probe: $probeDetail)" } else { '' }
        $stale = Get-SuperAgentStaleSandboxProcess -Port $port
        if (-not $stale) {
            throw "The OpenSandbox port is occupied but its API is not ready$detail. The listener is not a recognized OpenSandbox server process; check the service logs and configured address."
        }
        Write-Host "Restarting unresponsive OpenSandbox Server (PID $($stale.Id))..."
        try { Stop-Process -Id $stale.Id -Force -ErrorAction Stop }
        catch { throw "The OpenSandbox API is not ready$detail and its server process (PID $($stale.Id)) could not be stopped. Restart it manually and retry." }
        $releaseDeadline = [DateTime]::UtcNow.AddSeconds(15)
        while ((Test-SuperAgentTcp $address.Host $port) -and [DateTime]::UtcNow -lt $releaseDeadline) { Start-Sleep -Milliseconds 500 }
        if (Test-SuperAgentTcp $address.Host $port) {
            throw "The OpenSandbox API is not ready$detail and port $port is still occupied after stopping PID $($stale.Id). Check the service logs and configured address."
        }
    }
    $config = Join-Path $env:USERPROFILE '.sandbox.toml'
    if (-not (Test-Path -LiteralPath $config)) { throw 'OpenSandbox server configuration is missing. Configure ~/.sandbox.toml before starting the local server.' }
    if (-not $SandboxPython) {
        $dedicated = Join-Path $env:LOCALAPPDATA 'Super-Agent\opensandbox-server\Scripts\python.exe'
        $SandboxPython = if (Test-Path -LiteralPath $dedicated) { $dedicated } else { $PythonExe }
    }
    if (-not (Test-Path -LiteralPath $SandboxPython)) { throw 'OpenSandbox server Python was not found. Set -SandboxPython to its Python executable.' }
    $serverInstalled = $false
    try {
        $null = & $SandboxPython -c "import opensandbox_server" 2>$null
        $serverInstalled = ($LASTEXITCODE -eq 0)
    } catch { $serverInstalled = $false }
    if (-not $serverInstalled) { throw 'OpenSandbox Server is missing in the selected runtime. Install opensandbox-server==1.3.0 there, or set -SandboxPython.' }
    $logs = Join-Path $StateDir 'service-logs'
    $null = New-Item -ItemType Directory -Path $logs -Force
    $prefix = Join-Path $logs ('opensandbox-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + [Guid]::NewGuid().ToString('N'))
    Write-Host 'Starting OpenSandbox Server...'
    $guard = Join-Path $PSScriptRoot 'opensandbox_server_guard.py'
    if (-not (Test-Path -LiteralPath $guard)) { throw 'OpenSandbox Docker pipe guard is missing.' }
    $server = Start-Process -FilePath $SandboxPython -ArgumentList @('-I', ('"' + $guard + '"'), '--config', ('"' + $config + '"')) -WindowStyle Hidden -WorkingDirectory (Resolve-Path -LiteralPath $StateDir).Path -RedirectStandardOutput ($prefix + '.out.log') -RedirectStandardError ($prefix + '.err.log') -PassThru
    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    do {
        if ($server -and $server.HasExited) { throw 'OpenSandbox exited during startup. Check the Docker Engine connection and service-logs.' }
        if (Test-SuperAgentSandbox $domain $apiKey) {
            Write-Host 'OpenSandbox authenticated API is ready.' -ForegroundColor Green
            return
        }
        Start-Sleep -Seconds 1
    } while ([DateTime]::UtcNow -lt $deadline)
    throw 'OpenSandbox Server did not become ready. Check service-logs in the selected state directory and ~/.sandbox.toml.'
}

function Start-SuperAgentDependencies {
    param(
        [string]$Config = '', [string]$PythonExe, [string]$StateDir = 'log',
        [string]$PostgresService = 'postgresql-x64-19', [string]$SandboxPython = '',
        [int]$TimeoutSeconds = 120
    )
    $settings = $null
    if ($Config) {
        try { $settings = Get-Content -LiteralPath $Config -Raw -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop }
        catch { throw 'Cannot read the application configuration. Check its path and JSON syntax.' }
    }
    # An HA controller may have intentionally fenced even a loopback endpoint.
    if (-not ($settings -and ($settings.postgres_ha_system_id -or $settings.postgres_ha_standby))) {
        Start-SuperAgentPostgres -DatabaseUrl $env:SUPER_AGENT_DATABASE_URL -ServiceName $PostgresService -TimeoutSeconds $TimeoutSeconds
    }
    if ($settings -and $settings.executor_mode -in @('opensandbox', 'direct_model')) {
        Start-SuperAgentSandbox -Settings $settings -PythonExe $PythonExe -StateDir $StateDir -SandboxPython $SandboxPython -TimeoutSeconds $TimeoutSeconds
    }
}
