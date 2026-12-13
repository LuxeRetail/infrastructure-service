param(
    [string]$BaseUrl = "http://localhost:8080",
    [string]$Sku = "",
    [string]$LocationId = "CMB-01",
    [int]$Quantity = 2,
    [int]$OnHand = 5
)

$ErrorActionPreference = "Stop"
$compose = Join-Path (Split-Path $PSScriptRoot -Parent) "compose.yaml"
$script:failures = 0

function Pass([string]$message) {
    Write-Host "PASS  $message" -ForegroundColor Green
}

function Fail([string]$message) {
    Write-Host "FAIL  $message" -ForegroundColor Red
    $script:failures++
}

function Wait-Until([scriptblock]$condition, [int]$timeoutSeconds = 40) {
    $deadline = (Get-Date).AddSeconds($timeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        $value = & $condition
        if ($value) { return $value }
        Start-Sleep -Seconds 1
    }
    return $null
}

Write-Host "`n== Combined checkout check (order -> inventory -> SQS -> notification) ==" -ForegroundColor Cyan
Write-Host "baseUrl=$BaseUrl sku=$Sku location=$LocationId quantity=$Quantity`n"

# 1) health -----------------------------------------------------------------
# Services restart when the compose profile changes, so wait for each one
# instead of assuming they are already serving.
foreach ($svc in @("order-service", "inventory-service", "notification-service", "user-service", "product-service")) {
    $h = Wait-Until {
        try {
            $r = Invoke-RestMethod -Uri "$BaseUrl/health/$svc" -TimeoutSec 5
            if ($r.status -eq "UP") { $r } else { $null }
        } catch { $null }
    } 90
    if ($h) { Pass "$svc health UP" } else { Fail "$svc health did not become UP" }
}
if ($script:failures -gt 0) { Write-Host "`nStack is not ready. Start it with: docker compose up -d --build" -ForegroundColor Yellow; exit 1 }

# 2) identity ---------------------------------------------------------------
$auth = Invoke-RestMethod -Method Post -Uri "$BaseUrl/api/users/auth/dev-token" -ContentType "application/json" `
    -Body '{"subject":"combined-check","email":"combined-check@luxeretail.local","roles":["ADMIN"]}'
$jwt = $auth.accessToken
$adminHeaders = @{ Authorization = "Bearer $jwt" }
Pass "minted user-service admin token"

$stamp = (Get-Date -Format "yyyyMMddHHmmss") + "-" + (Get-Random -Minimum 1000 -Maximum 9999)

# The gateway derives checkout identity from the token and ignores any
# client-supplied X-Customer-Id, so onboard a customer with its own token.
$customerAuth = Invoke-RestMethod -Method Post -Uri "$BaseUrl/api/users/auth/dev-token" -ContentType "application/json" `
    -Body (@{ subject = "combined-check-$stamp"; email = "combined.$stamp@luxeretail.local"; roles = @("CUSTOMER") } | ConvertTo-Json)
$customerJwt = $customerAuth.accessToken
$customerHeaders = @{ Authorization = "Bearer $customerJwt" }
$me = Invoke-RestMethod -Method Post -Uri "$BaseUrl/api/users/me/customer" -Headers $customerHeaders `
    -ContentType "application/json" `
    -Body (@{ firstName = "Combined"; lastName = "Check"; contactEmail = "combined.$stamp@luxeretail.local"; locale = "en-US" } | ConvertTo-Json)
$customerId = $me.customerProfile.customerId
Pass "created customer $customerId ($($me.customerProfile.contactEmail))"

# 3) catalog + stock --------------------------------------------------------
# Order resolves names and prices from the catalog, so the check owns an
# employee, active category, product and variant with a unique SKU.
$employee = Invoke-RestMethod -Method Post -Uri "$BaseUrl/api/users/employees" -Headers $adminHeaders `
    -ContentType "application/json" `
    -Body (@{ employeeNumber = "CMB-$stamp"; firstName = "Combined"; lastName = "Check"; workEmail = "employee.$stamp@luxeretail.local" } | ConvertTo-Json)
$category = Invoke-RestMethod -Method Post -Uri "$BaseUrl/api/products/categories" -Headers $adminHeaders `
    -ContentType "application/json" `
    -Body (@{ name = "Combined $stamp"; slug = "combined-$stamp"; employeeId = $employee.employeeId } | ConvertTo-Json)
Invoke-RestMethod -Method Put -Uri "$BaseUrl/api/products/categories/$($category.categoryId)/status" -Headers $adminHeaders `
    -ContentType "application/json" -Body '{"status":"ACTIVE"}' | Out-Null
$product = Invoke-RestMethod -Method Post -Uri "$BaseUrl/api/products" -Headers $adminHeaders `
    -ContentType "application/json" `
    -Body (@{ categoryId = $category.categoryId; name = "Combined Check Item"; slug = "combined-check-$stamp"; employeeId = $employee.employeeId } | ConvertTo-Json)
if (-not $Sku) { $Sku = "CMB-$stamp" }
Invoke-RestMethod -Method Post -Uri "$BaseUrl/api/products/$($product.productId)/variants" -Headers $adminHeaders `
    -ContentType "application/json" `
    -Body (@{ sku = $Sku; variantName = "Default"; optionValues = @{ size = "one" }; unitPriceMinor = 1000; currency = "USD" } | ConvertTo-Json) | Out-Null
Invoke-RestMethod -Method Put -Uri "$BaseUrl/api/products/$($product.productId)/variants/$Sku/status" -Headers $adminHeaders `
    -ContentType "application/json" -Body '{"status":"ACTIVE"}' | Out-Null
Invoke-RestMethod -Method Put -Uri "$BaseUrl/api/products/$($product.productId)/status" -Headers $adminHeaders `
    -ContentType "application/json" -Body '{"status":"ACTIVE"}' | Out-Null
Pass "catalog ready: product $($product.productId) sku $Sku"

try {
    Invoke-RestMethod -Method Put -Uri "$BaseUrl/api/inventory/locations/$LocationId" -Headers $adminHeaders -ContentType "application/json" `
        -Body (@{ name = "Colombo Warehouse"; countryCode = "LK"; timezone = "Asia/Colombo" } | ConvertTo-Json) | Out-Null
    Pass "location $LocationId ready"
} catch {
    Fail "could not create location: $($_.Exception.Message)"
}

try {
    $current = Invoke-RestMethod -Uri "$BaseUrl/api/inventory/stock/$Sku/$LocationId" -Headers $adminHeaders -TimeoutSec 5
    Invoke-RestMethod -Method Put -Uri "$BaseUrl/api/inventory/stock/$Sku/$LocationId" -Headers $adminHeaders -ContentType "application/json" `
        -Body (@{ onHandQty = $OnHand; expectedVersion = [long]$current.version } | ConvertTo-Json) | Out-Null
} catch {
    Invoke-RestMethod -Method Put -Uri "$BaseUrl/api/inventory/stock/$Sku/$LocationId" -Headers $adminHeaders -ContentType "application/json" `
        -Body (@{ onHandQty = $OnHand; expectedVersion = 0 } | ConvertTo-Json) | Out-Null
}
$stock = Invoke-RestMethod -Uri "$BaseUrl/api/inventory/stock/$Sku/$LocationId" -Headers $adminHeaders
$baseline = [int]$stock.availableQty
Pass "stock ready: onHand=$($stock.onHandQty) reserved=$($stock.reservedQty) available=$baseline"

# 4) create order -----------------------------------------------------------
$orderBody = @{
    currency = "USD"
    items = @(@{ sku = $Sku; productName = "Combined Check Item"; unitPriceMinor = 1000; quantity = $Quantity })
    shippingAddress = @{ recipientName = "Nimal"; line1 = "12 Galle Rd"; city = "Colombo"; postalCode = "00100"; countryCode = "LK" }
} | ConvertTo-Json -Depth 5

$key = "combined-$stamp"
$order = Invoke-RestMethod -Method Post -Uri "$BaseUrl/api/orders" `
    -Headers @{ Authorization = "Bearer $customerJwt"; "Idempotency-Key" = $key } `
    -ContentType "application/json" -Body $orderBody
$orderId = $order.orderId
Pass "order $($order.orderNumber) created: status=$($order.status) total=$($order.totalMinor)"

if ($order.status -ne "RESERVED") {
    Fail "expected RESERVED after checkout, got $($order.status)"
    Write-Host "`nInventory/notification contract may be broken. See: docker compose logs order-service inventory-service" -ForegroundColor Yellow
    exit 1
}

$replay = Invoke-RestMethod -Method Post -Uri "$BaseUrl/api/orders" `
    -Headers @{ Authorization = "Bearer $customerJwt"; "Idempotency-Key" = $key } `
    -ContentType "application/json" -Body $orderBody
if ($replay.orderId -eq $orderId) { Pass "idempotent replay returned the same order" } else { Fail "replay created a different order" }

# 5) stock decreased --------------------------------------------------------
$afterReserve = Wait-Until {
    $s = Invoke-RestMethod -Uri "$BaseUrl/api/inventory/stock/$Sku/$LocationId" -Headers $adminHeaders
    if ([int]$s.availableQty -eq ($baseline - $Quantity)) { $s } else { $null }
} 15
if ($afterReserve) {
    Pass "stock reserved: available $baseline -> $($afterReserve.availableQty)"
} else {
    Fail "stock did not decrease by $Quantity (check inventory reservation)"
}

# 6) outbox + notification --------------------------------------------------
$events = Wait-Until {
    $rows = & docker compose -f $compose exec -T postgres psql -U luxeretail -d orders -t -A `
        -c "select event_id || '|' || event_type || '|' || case when published_at is not null then 't' else 'f' end from order_outbox where order_id='$orderId' order by occurred_at;"
    $parsed = @($rows | Where-Object { $_.Trim() } | ForEach-Object {
        $p = $_.Split("|")
        [pscustomobject]@{ eventId = $p[0].Trim(); type = $p[1].Trim(); published = ($p[2].Trim() -eq "t") }
    })
    if (($parsed | Where-Object { $_.type -eq "OrderCreated" -and $_.published }) -and
        ($parsed | Where-Object { $_.type -eq "OrderReserved" -and $_.published })) { $parsed } else { $null }
} 20

if (-not $events) {
    Fail "OrderCreated/OrderReserved were not published to SQS"
} else {
    Pass "outbox published OrderCreated + OrderReserved"
    foreach ($event in ($events | Where-Object { $_.type -in @("OrderCreated", "OrderReserved") })) {
        $delivery = Wait-Until {
            try {
                $d = @(Invoke-RestMethod -Uri "$BaseUrl/api/notifications/events/$($event.eventId)" -Headers @{ Authorization = "Bearer $jwt" })
                if ($d.Count -gt 0 -and $d[0].status -eq "SENT") { $d[0] } else { $null }
            } catch { $null }
        } 40
        if ($delivery) {
            Pass "$($event.type) notification SENT ($($delivery.templateCode), attempts=$($delivery.attemptCount))"
        } else {
            Fail "$($event.type) notification was not SENT in time (check notification-service logs)"
        }
    }
}

# 7) cancel + release -------------------------------------------------------
$cancelled = Invoke-RestMethod -Method Post -Uri "$BaseUrl/api/orders/$orderId/cancel?reason=combined%20check" -Headers $customerHeaders
if ($cancelled.status -eq "CANCELLED") { Pass "order cancelled" } else { Fail "cancel returned $($cancelled.status)" }

$afterCancel = Wait-Until {
    $s = Invoke-RestMethod -Uri "$BaseUrl/api/inventory/stock/$Sku/$LocationId" -Headers $adminHeaders
    if ([int]$s.availableQty -eq $baseline) { $s } else { $null }
} 15
if ($afterCancel) {
    Pass "stock released: available back to $($afterCancel.availableQty)"
} else {
    Fail "stock was not released after cancel"
}

$cancelEvent = Wait-Until {
    $rows = & docker compose -f $compose exec -T postgres psql -U luxeretail -d orders -t -A `
        -c "select event_id from order_outbox where order_id='$orderId' and event_type='OrderCancelled' and published_at is not null;"
    $id = ($rows | Where-Object { $_.Trim() } | Select-Object -First 1)
    if ($id) { $id.Trim() } else { $null }
} 20

if (-not $cancelEvent) {
    Fail "OrderCancelled was not published"
} else {
    $delivery = Wait-Until {
        try {
            $d = @(Invoke-RestMethod -Uri "$BaseUrl/api/notifications/events/$cancelEvent" -Headers @{ Authorization = "Bearer $jwt" })
            if ($d.Count -gt 0 -and $d[0].status -eq "SENT") { $d[0] } else { $null }
        } catch { $null }
    } 40
    if ($delivery) {
        Pass "OrderCancelled notification SENT ($($delivery.templateCode))"
    } else {
        Fail "OrderCancelled notification was not SENT in time"
    }
}

# summary -------------------------------------------------------------------
Write-Host "`n------------------------------------------------------------"
if ($script:failures -eq 0) {
    Write-Host "RESULT: ALL CHECKS PASSED" -ForegroundColor Green
    Write-Host "Order: $($order.orderNumber) ($orderId)"
    exit 0
} else {
    Write-Host "RESULT: $($script:failures) CHECK(S) FAILED" -ForegroundColor Red
    exit 1
}
