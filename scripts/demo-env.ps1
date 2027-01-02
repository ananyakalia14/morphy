param(
    [ValidateSet('up', 'down', 'status', 'config')]
    [string]$Action = 'up',
    [switch]$IncludeExtraDbs,
    [switch]$IncludeOllama
)

$ErrorActionPreference = 'Stop'
$RepoRoot = Resolve-Path (Join-Path $PSScriptRoot '..')
$EnvFile = Join-Path $RepoRoot '.local\demo.env'
$ComposeFile = Join-Path $RepoRoot 'docker-compose.demo.yml'

if (-not (Test-Path (Split-Path $EnvFile))) {
    New-Item -ItemType Directory -Path (Split-Path $EnvFile) -Force | Out-Null
}

if (-not (Test-Path $EnvFile)) {
    Write-Host "Generating disposable local demo secrets in .local/demo.env (gitignored)..."
    $encKey = python -c "import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"
    $resKey = python -c "import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"
    $grantKey = python -c "import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"
    $pgPass = python -c "import secrets; print(secrets.token_hex(16))"
    @(
        "MORPHY_DEMO_PG_PASSWORD=$pgPass"
        "MORPHY_ENCRYPTION_KEY=$encKey"
        "MORPHY_RESULT_KEY=$resKey"
        "MORPHY_RELEASE_GRANT_SECRET=$grantKey"
        "MORPHY_INFERENCE_ENABLED=0"
    ) | Set-Content -Path $EnvFile -Encoding ASCII
}

$argsList = @('compose', '-f', $ComposeFile, '--env-file', $EnvFile)
if ($IncludeExtraDbs) { $argsList += @('--profile', 'extra-dbs') }
if ($IncludeOllama) { $argsList += @('--profile', 'local-ai') }

switch ($Action) {
    'config' {
        & docker @argsList config --quiet
        Write-Host "docker-compose.demo.yml validated cleanly."
    }
    'up' {
        & docker @argsList up -d --build
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        Write-Host "Waiting for API liveness probe..."
        for ($i = 0; $i -lt 20; $i++) {
            try {
                $r = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8000/api/health/live' -TimeoutSec 2
                if ($r.StatusCode -eq 200) { break }
            } catch { Start-Sleep -Seconds 2 }
        }
        Write-Host "MORPHY zero-cost local demo is ready (synthetic data only):"
        Write-Host "  Studio UI:   http://127.0.0.1:5173"
        Write-Host "  Engine API:  http://127.0.0.1:8000/api/health/ready"
    }
    'status' {
        & docker @argsList ps
    }
    'down' {
        & docker @argsList down --remove-orphans
    }
}
