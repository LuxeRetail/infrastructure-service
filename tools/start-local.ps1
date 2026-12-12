param([switch]$SkipBuild, [string]$BaseUrl = 'http://localhost:8080', [string]$Python = 'python')
$ErrorActionPreference = 'Stop'
$infra = Split-Path $PSScriptRoot -Parent
$saved = @{}
foreach ($name in @('INVENTORY_MODE', 'NOTIFICATION_CONSUMER_ENABLED', 'PRODUCT_USER_SERVICE_TOKEN', 'ORDER_USER_SERVICE_TOKEN', 'NOTIFICATION_USER_SERVICE_TOKEN')) {
    $saved[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
}
function Compose {
    & docker compose --project-directory $infra @args
    if ($LASTEXITCODE) { throw "Docker Compose failed: $args" }
}
function Wait-Health([string]$path) {
    $deadline = (Get-Date).AddSeconds(120)
    while ((Get-Date) -lt $deadline) {
        try {
            $health = Invoke-RestMethod "$BaseUrl$path" -TimeoutSec 4
            if ($health.status -eq 'UP') { Write-Host "UP $path"; return }
        } catch { }
        Start-Sleep -Seconds 1
    }
    throw "Timed out waiting for $BaseUrl$path; inspect docker compose logs"
}
try {
    Compose config --quiet
    if (-not $SkipBuild) {
        Compose build api-gateway user-service product-service product-migrations inventory-service order-service notification-service
    }
    Compose up -d --wait postgres user-db product-db inventory-db notification-db elasticmq
    # Init SQL only runs on empty volumes; preserve old volumes and create only the missing database.
    $configuration = (& docker compose --project-directory $infra config --format json | ConvertFrom-Json)
    if ($LASTEXITCODE) { throw 'Cannot read Compose configuration' }
    $dbUser = $configuration.services.postgres.environment.POSTGRES_USER
    $exists = Compose exec -T postgres psql -U $dbUser -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='orders'"
    if (-not ($exists -match '1')) { Compose exec -T postgres createdb -U $dbUser orders }
    # Legacy backfills require a quiet writer. A migration failure leaves it stopped.
    Compose stop user-service inventory-service notification-service
    foreach ($migration in @(@('user-service', 'USER_DB_PORT', '8002'), @('inventory-service', 'INVENTORY_DB_PORT', '8003'), @('notification-service', 'NOTIFICATION_DB_PORT', '8004'))) {
        $port = [Environment]::GetEnvironmentVariable($migration[1], 'Process')
        if (-not $port) { $port = $migration[2] }
        & $Python "$PSScriptRoot/dynamo-migrate.py" $migration[0] --endpoint "http://127.0.0.1:$port" --local
        if ($LASTEXITCODE) { throw "Migration failed for $($migration[0]); application startup stopped" }
    }
    Compose run --rm --no-deps product-migrations up
    $env:INVENTORY_MODE = 'http'
    $env:NOTIFICATION_CONSUMER_ENABLED = 'false'
    Compose up -d --no-build --no-deps user-service product-service inventory-service order-service api-gateway
    Wait-Health '/actuator/health'
    Wait-Health '/health/user-service'
    # Local-only service identities; tokens never leave process/container environment.
    foreach ($identity in @('product', 'order', 'notification')) {
        $auth = Invoke-RestMethod -Method Post -Uri "$BaseUrl/api/users/auth/dev-token" -ContentType 'application/json' `
            -Body (@{ subject = "$identity-service"; roles = @('SERVICE') } | ConvertTo-Json)
        if (-not $auth.accessToken) { throw 'Local token endpoint did not return accessToken' }
        [Environment]::SetEnvironmentVariable(($identity.ToUpperInvariant() + '_USER_SERVICE_TOKEN'), $auth.accessToken, 'Process')
    }
    $env:NOTIFICATION_CONSUMER_ENABLED = 'true'
    Compose up -d --no-build --no-deps product-service order-service notification-service
    foreach ($service in @('product-service','inventory-service','order-service','notification-service')) {
        Wait-Health "/health/$service"
    }
    Write-Host 'Local stack ready. Run: python tools/integration-check.py'
    Write-Host 'Rerun this launcher when the local service token expires.'
} finally {
    foreach ($name in $saved.Keys) {
        [Environment]::SetEnvironmentVariable($name, $saved[$name], 'Process')
    }
}
