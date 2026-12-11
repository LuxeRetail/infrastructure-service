param(
    [string]$BaseUrl = "http://localhost:8080",
    [string]$Sku = "SKU1",
    [string]$LocationId = "CMB-01",
    [int]$Quantity = 2,
    [int]$OnHand = 5
)

$ErrorActionPreference = "Stop"
$compose = Join-Path (Split-Path $PSScriptRoot -Parent) "compose.yaml"
$stamp = (Get-Date -Format "yyyyMMdd-HHmmss") + "-" + (Get-Random -Minimum 1000 -Maximum 9999)
$evidenceDir = Join-Path (Split-Path $PSScriptRoot -Parent) "evidence"
New-Item -ItemType Directory -Force -Path $evidenceDir | Out-Null
$logPath = Join-Path $evidenceDir "run-$stamp.txt"
$script:log = New-Object System.Text.StringBuilder

function Line([string]$text) {
    Write-Host $text
    [void]$script:log.AppendLine($text)
}

function Step([string]$title) {
    Line ""
    Line ("============================================================")
    Line ("  " + $title)
    Line ("============================================================")
}

function Ok([string]$text) {
    Write-Host ("  PASS  " + $text) -ForegroundColor Green
    [void]$script:log.AppendLine("  PASS  $text")
}

function Bad([string]$text) {
    Write-Host ("  FAIL  " + $text) -ForegroundColor Red
    [void]$script:log.AppendLine("  FAIL  $text")
}

function Show([string]$label, $value) {
    $json = $value | ConvertTo-Json -Depth 8
    Line ("  " + $label + ":")
    foreach ($l in ($json -split "`r?`n")) { Line ("    " + $l) }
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

Line "LuxeRetail - Order Service evidence run"
Line ("time   : " + (Get-Date -Format "yyyy-MM-dd HH:mm:ss"))
Line ("target : " + $BaseUrl)
Line ("saved  : " + $logPath)

# ---------------------------------------------------------------------------
Step "STEP 1 - Health checks (through the API gateway)"
# ---------------------------------------------------------------------------
foreach ($svc in @("order-service", "inventory-service", "notification-service", "user-service")) {
    try {
        $h = Invoke-RestMethod -Uri "$BaseUrl/health/$svc" -TimeoutSec 5
        if ($h.status -eq "UP") { Ok "$svc = UP" } else { Bad "$svc = $($h.status)" }
    } catch {
        Bad "$svc health failed: $($_.Exception.Message)"
    }
}

# ---------------------------------------------------------------------------
Step "STEP 2 - Create a customer in user-service (needed for notifications)"
# ---------------------------------------------------------------------------
$auth = Invoke-RestMethod -Method Post -Uri "$BaseUrl/api/users/auth/dev-token" -ContentType "application/json" `
    -Body '{"subject":"evidence-run","email":"evidence@luxeretail.local","roles":["ADMIN"]}'
$jwt = $auth.accessToken
Line "  POST /api/users/auth/dev-token -> admin JWT (roles: $($auth.roles -join ','))"

$customerBody = @{
    firstName = "Evidence"
    lastName  = "Demo"
    contactEmail = "evidence.$stamp@luxeretail.local"
    locale = "en-US"
} | ConvertTo-Json
$customer = Invoke-RestMethod -Method Post -Uri "$BaseUrl/api/users/customers" `
    -Headers @{ Authorization = "Bearer $jwt" } -ContentType "application/json" -Body $customerBody
$customerId = $customer.customerId
Show "POST /api/users/customers -> 201" $customer

# ---------------------------------------------------------------------------
Step "STEP 3 - Seed inventory (location + stock)"
# ---------------------------------------------------------------------------
try {
    Invoke-RestMethod -Method Put -Uri "$BaseUrl/api/inventory/locations/$LocationId" -ContentType "application/json" `
        -Body (@{ name = "Colombo Warehouse"; countryCode = "LK"; timezone = "Asia/Colombo" } | ConvertTo-Json) | Out-Null
    Ok "location $LocationId ready"
} catch {
    Line ("  (location step) " + $_.Exception.Message)
}

try {
    $cur = Invoke-RestMethod -Uri "$BaseUrl/api/inventory/stock/$Sku/$LocationId" -TimeoutSec 5
    $stock = Invoke-RestMethod -Method Put -Uri "$BaseUrl/api/inventory/stock/$Sku/$LocationId" -ContentType "application/json" `
        -Body (@{ onHandQty = $OnHand; expectedVersion = [long]$cur.version } | ConvertTo-Json)
} catch {
    $stock = Invoke-RestMethod -Method Put -Uri "$BaseUrl/api/inventory/stock/$Sku/$LocationId" -ContentType "application/json" `
        -Body (@{ onHandQty = $OnHand; expectedVersion = 0 } | ConvertTo-Json)
}
Show "PUT /api/inventory/stock/$Sku/$LocationId -> stock ready" $stock
$baseline = [int]$stock.availableQty

# ---------------------------------------------------------------------------
Step "STEP 4 - Create an order (order-service)"
# ---------------------------------------------------------------------------
$orderBody = @{
    currency = "USD"
    items = @(@{ sku = $Sku; productName = "Evidence Shoe"; unitPriceMinor = 1000; quantity = $Quantity })
    shippingAddress = @{ recipientName = "Nimal"; line1 = "12 Galle Rd"; city = "Colombo"; postalCode = "00100"; countryCode = "LK" }
} | ConvertTo-Json -Depth 5
$idemKey = "evidence-$stamp"

Line "  POST /api/orders"
Line "    X-Customer-Id   : $customerId"
Line "    Idempotency-Key : $idemKey"
Show "request body" ($orderBody | ConvertFrom-Json)

$order = Invoke-RestMethod -Method Post -Uri "$BaseUrl/api/orders" `
    -Headers @{ "X-Customer-Id" = $customerId; "Idempotency-Key" = $idemKey } `
    -ContentType "application/json" -Body $orderBody
$orderId = $order.orderId
Show "response -> 201 Created" $order
if ($order.status -eq "RESERVED") { Ok "order status is RESERVED" } else { Bad "expected RESERVED, got $($order.status)" }

# ---------------------------------------------------------------------------
Step "STEP 5 - Idempotent replay (same key must NOT create a new order)"
# ---------------------------------------------------------------------------
$replay = Invoke-RestMethod -Method Post -Uri "$BaseUrl/api/orders" `
    -Headers @{ "X-Customer-Id" = $customerId; "Idempotency-Key" = $idemKey } `
    -ContentType "application/json" -Body $orderBody
Show "response -> replay" $replay
if ($replay.orderId -eq $orderId) { Ok "same orderId returned (no duplicate)" } else { Bad "replay created a different order" }

# ---------------------------------------------------------------------------
Step "STEP 6 - Get the order by id"
# ---------------------------------------------------------------------------
$got = Invoke-RestMethod -Uri "$BaseUrl/api/orders/$orderId"
Show "GET /api/orders/$orderId -> 200" $got

# ---------------------------------------------------------------------------
Step "STEP 7 - List this customer's orders"
# ---------------------------------------------------------------------------
$list = @(Invoke-RestMethod -Uri "$BaseUrl/api/orders?customerId=$customerId")
Line ("  GET /api/orders?customerId=$customerId -> 200 (" + $list.Count + " orders)")
foreach ($o in $list) { Line ("    " + $o.orderNumber + "  " + $o.status + "  " + $o.totalMinor) }

# ---------------------------------------------------------------------------
Step "STEP 8 - Inventory after reservation"
# ---------------------------------------------------------------------------
$afterReserve = Wait-Until {
    $s = Invoke-RestMethod -Uri "$BaseUrl/api/inventory/stock/$Sku/$LocationId"
    if ([int]$s.availableQty -eq ($baseline - $Quantity)) { $s } else { $null }
} 20
if ($afterReserve) {
    Show "GET /api/inventory/stock/$Sku/$LocationId" $afterReserve
    Ok "stock reserved: available $baseline -> $($afterReserve.availableQty)"
} else {
    Bad "stock did not decrease by $Quantity (check INVENTORY_MODE=http)"
}

# ---------------------------------------------------------------------------
Step "STEP 9 - Transactional outbox events (database)"
# ---------------------------------------------------------------------------
$events = Wait-Until {
    $rows = & docker compose -f $compose exec -T postgres psql -U luxeretail -d orders -t -A `
        -c "select event_id || '|' || event_type || '|' || case when published_at is not null then 'published' else 'pending' end from order_outbox where order_id='$orderId' order by occurred_at;"
    $parsed = @($rows | Where-Object { $_.Trim() } | ForEach-Object {
        $p = $_.Split("|")
        [pscustomobject]@{ eventId = $p[0].Trim(); type = $p[1].Trim(); state = $p[2].Trim() }
    })
    if (($parsed | Where-Object { $_.type -eq "OrderCreated" -and $_.state -eq "published" }) -and
        ($parsed | Where-Object { $_.type -eq "OrderReserved" -and $_.state -eq "published" })) { $parsed } else { $null }
} 25
if ($events) {
    foreach ($e in $events) { Line ("  " + $e.type.PadRight(16) + $e.state + "  (eventId=" + $e.eventId + ")") }
    Ok "OrderCreated + OrderReserved published to SQS"
} else {
    Bad "OrderCreated/OrderReserved were not published"
}

# ---------------------------------------------------------------------------
Step "STEP 10 - Notification deliveries (ORDER_CREATED / ORDER_RESERVED)"
# ---------------------------------------------------------------------------
if ($events) {
    foreach ($e in ($events | Where-Object { $_.type -in @("OrderCreated", "OrderReserved") })) {
        $d = Wait-Until {
            try {
                $r = @(Invoke-RestMethod -Uri "$BaseUrl/api/notifications/events/$($e.eventId)" -Headers @{ Authorization = "Bearer $jwt" })
                if ($r.Count -gt 0 -and $r[0].status -eq "SENT") { $r[0] } else { $null }
            } catch { $null }
        } 40
        if ($d) { Ok "$($e.type) -> notification $($d.status) ($($d.templateCode), attempts=$($d.attemptCount))" }
        else { Bad "$($e.type) -> notification not SENT in time" }
    }
}

# ---------------------------------------------------------------------------
Step "STEP 11 - Cancel the order (stock release / compensation)"
# ---------------------------------------------------------------------------
$cancel = Invoke-RestMethod -Method Post -Uri "$BaseUrl/api/orders/$orderId/cancel?reason=evidence%20demo"
Show "POST /api/orders/$orderId/cancel -> 200" $cancel
if ($cancel.status -eq "CANCELLED") { Ok "order is CANCELLED" } else { Bad "cancel returned $($cancel.status)" }

$afterCancel = Wait-Until {
    $s = Invoke-RestMethod -Uri "$BaseUrl/api/inventory/stock/$Sku/$LocationId"
    if ([int]$s.availableQty -eq $baseline) { $s } else { $null }
} 20
if ($afterCancel) {
    Show "GET /api/inventory/stock/$Sku/$LocationId (after cancel)" $afterCancel
    Ok "stock released: available back to $($afterCancel.availableQty)"
} else {
    Bad "stock was not released after cancel"
}

# ---------------------------------------------------------------------------
Step "STEP 12 - OrderCancelled notification"
# ---------------------------------------------------------------------------
$cancelEvent = Wait-Until {
    $rows = & docker compose -f $compose exec -T postgres psql -U luxeretail -d orders -t -A `
        -c "select event_id from order_outbox where order_id='$orderId' and event_type='OrderCancelled' and published_at is not null;"
    $id = ($rows | Where-Object { $_.Trim() } | Select-Object -First 1)
    if ($id) { $id.Trim() } else { $null }
} 25
if ($cancelEvent) {
    $d = Wait-Until {
        try {
            $r = @(Invoke-RestMethod -Uri "$BaseUrl/api/notifications/events/$cancelEvent" -Headers @{ Authorization = "Bearer $jwt" })
            if ($r.Count -gt 0 -and $r[0].status -eq "SENT") { $r[0] } else { $null }
        } catch { $null }
    } 40
    if ($d) { Ok "OrderCancelled -> notification $($d.status) ($($d.templateCode))" }
    else { Bad "OrderCancelled notification not SENT in time" }
} else {
    Bad "OrderCancelled was not published"
}

# ---------------------------------------------------------------------------
Step "SUMMARY"
# ---------------------------------------------------------------------------
Line "  order number : $($order.orderNumber)"
Line "  order id     : $orderId"
Line "  customer id  : $customerId"
Line "  SKU          : $Sku @ $LocationId"
Line "  evidence file: $logPath"
Line ""
Line "  Open the evidence folder with:  explorer `"$evidenceDir`""

[System.IO.File]::WriteAllText($logPath, $script:log.ToString(), (New-Object System.Text.UTF8Encoding($false)))
Write-Host ""
Write-Host "Evidence saved to $logPath" -ForegroundColor Cyan
