# Dependency preparation shared by the Windows launchers.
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

function Test-SuperAgentSandbox {
    param([string]$Domain, [string]$ApiKey)
    $headers = @{}
    if ($ApiKey) { $headers['OPEN-SANDBOX-API-KEY'] = $ApiKey }
    try {
        $response = Invoke-WebRequest -Uri ($Domain.TrimEnd('/') + '/sandboxes') -Headers $headers -UseBasicParsing -TimeoutSec 3 -ErrorAction Stop
        return ($response.StatusCode -eq 200)
    } catch {
        if ($_.Exception.Response -and [int]$_.Exception.Response.StatusCode -in @(401, 403)) {
            throw 'OpenSandbox rejected authentication. Check the configured API key environment variable and server configuration.'
        }
        return $false
    }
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
    if (Test-SuperAgentSandbox $domain $apiKey) { return }
    if (-not $address.IsLoopback) { throw 'Remote OpenSandbox is unavailable. Check the remote service and network.' }
    if (Test-SuperAgentTcp $address.Host $address.Port) {
        throw 'The OpenSandbox port is occupied but its API is not ready. Check the service logs and configured address.'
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
    $null = Start-Process -FilePath $SandboxPython -ArgumentList @('-m', 'opensandbox_server.cli', '--config', ('"' + $config + '"')) -WindowStyle Hidden -WorkingDirectory (Resolve-Path -LiteralPath $StateDir).Path -RedirectStandardOutput ($prefix + '.out.log') -RedirectStandardError ($prefix + '.err.log') -PassThru
    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    do {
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
    Start-SuperAgentPostgres -DatabaseUrl $env:SUPER_AGENT_DATABASE_URL -ServiceName $PostgresService -TimeoutSeconds $TimeoutSeconds
    if ($settings -and $settings.executor_mode -in @('opensandbox', 'direct_model')) {
        Start-SuperAgentSandbox -Settings $settings -PythonExe $PythonExe -StateDir $StateDir -SandboxPython $SandboxPython -TimeoutSeconds $TimeoutSeconds
    }
}
