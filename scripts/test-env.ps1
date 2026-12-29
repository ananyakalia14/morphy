param(
  [ValidateSet("up", "status", "migrate", "test", "down")]
  [string]$Action = "status",
  [string]$Python = "python",
  [switch]$IncludeOllama
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$ComposeFile = Join-Path $RepoRoot "docker-compose.test.yml"
$Project = "morphy-test"

$PgPort = if ($env:MORPHY_PG_PORT) { $env:MORPHY_PG_PORT } else { "55422" }
$MySqlPort = if ($env:MORPHY_MYSQL_PORT) { $env:MORPHY_MYSQL_PORT } else { "55336" }
$MariaDbPort = if ($env:MORPHY_MARIADB_PORT) { $env:MORPHY_MARIADB_PORT } else { "55337" }
$RedisPort = if ($env:MORPHY_REDIS_PORT) { $env:MORPHY_REDIS_PORT } else { "56380" }
$RedisStackPort = if ($env:MORPHY_REDIS_STACK_PORT) { $env:MORPHY_REDIS_STACK_PORT } else { "56379" }

function Invoke-Compose {
  param([string[]]$ArgsList)
  & docker compose -p $Project -f $ComposeFile @ArgsList
  if ($LASTEXITCODE -ne 0) {
    throw "docker compose failed with exit code $LASTEXITCODE"
  }
}

function Apply-Fixtures {
  $pgId = (& docker compose -p $Project -f $ComposeFile ps -q postgres).Trim()
  $myId = (& docker compose -p $Project -f $ComposeFile ps -q mysql).Trim()
  $maId = (& docker compose -p $Project -f $ComposeFile ps -q mariadb).Trim()
  if (-not $pgId -or -not $myId -or -not $maId) {
    throw "Start the stack first with: ./scripts/test-env.ps1 -Action up"
  }

  Write-Host "Applying PostgreSQL fixture, migrations, and RLS SQL checks..."
  Get-Content -Raw (Join-Path $RepoRoot "tests/postgres-fixture.sql") | & docker exec -i $pgId psql -U postgres -d postgres -X -v ON_ERROR_STOP=1
  if ($LASTEXITCODE -ne 0) { throw "postgres-fixture.sql failed" }

  Get-ChildItem (Join-Path $RepoRoot "migrations/*.sql") | Sort-Object Name | ForEach-Object {
    Write-Host "  -> $($_.Name)"
    Get-Content -Raw $_.FullName | & docker exec -i $pgId psql -U postgres -d postgres -X -v ON_ERROR_STOP=1
    if ($LASTEXITCODE -ne 0) { throw "Migration $($_.Name) failed" }
  }

  foreach ($check in @("tests/control-plane.sql", "tests/saved-queries.sql", "tests/dashboards.sql")) {
    Write-Host "  -> $check"
    Get-Content -Raw (Join-Path $RepoRoot $check) | & docker exec -i $pgId psql -U postgres -d postgres -X -v ON_ERROR_STOP=1
    if ($LASTEXITCODE -ne 0) { throw "$check failed" }
  }

  Write-Host "Applying MySQL 8.4 fixture..."
  Get-Content -Raw (Join-Path $RepoRoot "tests/mysql-family.sql") | & docker exec -i -e MYSQL_PWD=fixture-root $myId mysql -uroot --default-character-set=utf8mb4
  if ($LASTEXITCODE -ne 0) { throw "MySQL fixture failed" }

  Write-Host "Applying MariaDB 11.4 fixture..."
  Get-Content -Raw (Join-Path $RepoRoot "tests/mysql-family.sql") | & docker exec -i -e MYSQL_PWD=fixture-root $maId mariadb -uroot --default-character-set=utf8mb4
  if ($LASTEXITCODE -ne 0) { throw "MariaDB fixture failed" }

  Write-Host "All disposable test fixtures applied cleanly."
}

switch ($Action) {
  "up" {
    Invoke-Compose @("up", "-d", "--wait")
    Invoke-Compose @("ps")
  }
  "status" {
    Invoke-Compose @("ps")
  }
  "migrate" {
    Apply-Fixtures
  }
  "test" {
    $env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = "1"
    $env:MORPHY_EMBEDDINGS = "off"
    $env:MORPHY_INTEGRATION_DSN = "postgresql://postgres@127.0.0.1:${PgPort}/postgres"
    $env:MORPHY_TEST_REDIS_URL = "redis://127.0.0.1:${RedisPort}/0"
    $env:MORPHY_TEST_SEARCH_URL = "redis://127.0.0.1:${RedisStackPort}/0"
    if ($IncludeOllama) {
      $env:MORPHY_TEST_OLLAMA = "1"
    } else {
      Remove-Item Env:MORPHY_TEST_OLLAMA -ErrorAction SilentlyContinue
    }
    Push-Location (Join-Path $RepoRoot "backend")
    try {
      Write-Host "=== Backend + PostgreSQL (port $PgPort) + Redis (port $RedisPort) + Redis Stack (port $RedisStackPort) ==="
      Remove-Item Env:MORPHY_TEST_MYSQL_URI -ErrorAction SilentlyContinue
      & $Python -m pytest tests -v --no-header
      if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

      Write-Host "=== MySQL 8.4 integration (port $MySqlPort) ==="
      $env:MORPHY_TEST_MYSQL_URI = "mysql://morphy_reader:fixture-read-only@127.0.0.1:${MySqlPort}/morphy_fixture?sslmode=disable"
      & $Python -m pytest tests/test_mysql.py -v --no-header
      if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

      Write-Host "=== MariaDB 11.4 integration (port $MariaDbPort) ==="
      $env:MORPHY_TEST_MYSQL_URI = "mariadb://morphy_reader:fixture-read-only@127.0.0.1:${MariaDbPort}/morphy_fixture?sslmode=disable"
      & $Python -m pytest tests/test_mysql.py -v --no-header
      if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    } finally {
      Pop-Location
    }
  }
  "down" {
    # Stops only the morphy-test compose project containers/networks without
    # removing unrelated containers or named volumes.
    Invoke-Compose @("down", "--remove-orphans")
  }
}
