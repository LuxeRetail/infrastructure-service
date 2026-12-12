param([switch]$SkipBuild, [switch]$SkipFrontend, [string]$BaseUrl = 'http://localhost:8080')
$ErrorActionPreference = 'Stop'
$infra = Split-Path $PSScriptRoot -Parent
$saved = @{}
foreach ($name in @('INVENTORY_MODE', 'INVENTORY_BASE_URL', 'INVENTORY_SIGNING_ENABLED', 'NOTIFICATION_CONSUMER_ENABLED', 'PRODUCT_USER_SERVICE_TOKEN', 'ORDER_USER_SERVICE_TOKEN', 'NOTIFICATION_USER_SERVICE_TOKEN')) {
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
function Wait-Ok([string]$url) {
    $deadline = (Get-Date).AddSeconds(180)
    while ((Get-Date) -lt $deadline) {
        try {
            $health = Invoke-RestMethod $url -TimeoutSec 4
            if ($health.status -eq 'ok') { Write-Host "UP $url"; return }
        } catch { }
        Start-Sleep -Seconds 1
    }
    throw "Timed out waiting for $url; inspect docker compose logs"
}
try {
    Compose config --quiet
    if (-not $SkipBuild) {
        $build = @('api-gateway', 'user-service', 'product-service', 'product-migrations', 'inventory-service', 'order-service', 'notification-service')
        if (-not $SkipFrontend) { $build += 'frontend' }
        Compose build @build
    }
    Compose up -d --wait postgres user-db product-db inventory-db notification-db elasticmq
    # Init SQL only runs on empty volumes; preserve old volumes and create only the missing database.
    $configuration = (& docker compose --project-directory $infra config --format json | ConvertFrom-Json)
    if ($LASTEXITCODE) { throw 'Cannot read Compose configuration' }
    $dbUser = $configuration.services.postgres.environment.POSTGRES_USER
    $exists = Compose exec -T postgres psql -U $dbUser -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='orders'"
    if (-not ($exists -match '1')) { Compose exec -T postgres createdb -U $dbUser orders }
    Compose run --rm --no-deps product-migrations up
    $env:INVENTORY_MODE = 'http'
    # Pin the local stack to the local inventory service. A stale INVENTORY_BASE_URL
    # or signing flag from a shell session would otherwise send checkouts to the
    # AWS API Gateway (or fail SigV4) and produce split-brain stock.
    $env:INVENTORY_BASE_URL = 'http://inventory-service:8083'
    $env:INVENTORY_SIGNING_ENABLED = 'false'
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
    if (-not $SkipFrontend) {
        Compose up -d --no-build --no-deps frontend
        Wait-Ok 'http://localhost:3000/api/health'
    }
    Write-Host 'Local stack ready. Storefront: http://localhost:3000'
    Write-Host 'Run: python tools/integration-check.py --storefront-url http://localhost:3000'
    Write-Host 'Rerun this launcher when the local service token expires.'
} finally {
    foreach ($name in $saved.Keys) {
        [Environment]::SetEnvironmentVariable($name, $saved[$name], 'Process')
    }
}
