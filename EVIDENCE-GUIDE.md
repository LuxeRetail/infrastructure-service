# Evidence Guide — LuxeRetail Order Service

How to prove the Order Service works, both from the terminal and from Postman.
Take a screenshot at every numbered step; the saved text log is also evidence.

---

## Before you start

1. Start Docker Desktop and the stack:

   ```bat
   cd C:\Users\CHAMA COMPUTERS\Desktop\LuxeRetail\infrastructure-service
   docker compose up -d
   ```

2. Wait until every service is healthy:

   ```bat
   docker compose ps
   ```

   `order-service`, `inventory-service`, `notification-service`, `user-service`,
   `postgres`, `dynamodb`, `elasticmq`, `api-gateway` must all be `Up`.

   > If `order-service` shows `INVENTORY_MODE=stub` when you run
   > `docker compose exec order-service sh -c "env | grep INVENTORY"`, clear any
   > shell variables first (`set "INVENTORY_MODE="`) and run
   > `docker compose up -d --force-recreate order-service`.

---

## A. Terminal evidence (one command)

```bat
cd C:\Users\CHAMA COMPUTERS\Desktop\LuxeRetail\infrastructure-service
powershell -ExecutionPolicy Bypass -File tools\evidence.ps1
```

This prints a numbered report:
health → customer → stock → create order → idempotent replay → get → list →
stock reserved → outbox published → notifications SENT → cancel → stock released →
cancel notification.

At the end it saves the same output to:

```bat
explorer evidence
```

Open `evidence\run-<timestamp>.txt` and screenshot it. That single file is strong
evidence for the report.

### What the script proves

| Step | Evidence |
|---|---|
| Health | all four services `UP` |
| Create order | `201 Created`, status `RESERVED`, real `orderNumber` |
| Idempotency replay | same `orderId`, no duplicate |
| Get order | `200 OK` with items and addresses |
| List orders | customer's orders returned |
| Inventory | available `5 -> 3` |
| Outbox | `OrderCreated` + `OrderReserved` **published** |
| Notification | `ORDER_CREATED`, `ORDER_RESERVED` **SENT** |
| Cancel | status `CANCELLED`, stock back to `5` |
| Cancel notification | `ORDER_CANCELLED` **SENT** |

### Individual commands (if you want manual screenshots)

```bat
:: health
curl http://localhost:8080/health/order-service
```

```bat
:: create order (Windows cmd: note the escaped quotes)
curl -i -X POST http://localhost:8080/api/orders ^
  -H "X-Customer-Id: cust-evidence" ^
  -H "Idempotency-Key: demo-key-1" ^
  -H "Content-Type: application/json" ^
  -d "{\"currency\":\"USD\",\"items\":[{\"sku\":\"SKU1\",\"productName\":\"Shoe\",\"unitPriceMinor\":1000,\"quantity\":2}],\"shippingAddress\":{\"recipientName\":\"Nimal\",\"line1\":\"12 Galle Rd\",\"city\":\"Colombo\",\"postalCode\":\"00100\",\"countryCode\":\"LK\"}}"
```

```bat
:: get order (replace the id from the create response)
curl http://localhost:8080/api/orders/<orderId>
```

```bat
:: list orders
curl "http://localhost:8080/api/orders?customerId=cust-evidence"
```

```bat
:: database evidence
docker compose exec postgres psql -U luxeretail -d orders -c "select order_number,status,total_minor from orders order by created_at desc limit 5;"
docker compose exec postgres psql -U luxeretail -d orders -c "select event_type,published_at is not null as published from order_outbox order by occurred_at desc limit 5;"
```

---

## B. Postman evidence

### B1. Import

1. Open **Postman**.
2. **Import** → **Files** → select:
   - `..\order-service\postman\OrderService.postman_collection.json`
   - `..\order-service\postman\OrderService.local.postman_environment.json`
3. Top-right environment selector → choose **Order Service (local)**.

> If you changed an environment variable before, delete the old collection and
> environment first and re-import — empty environment values override collection
> values.

### B2. Run the Happy path folder

Open **Order Service → 1. Happy path** and run each request **in order**:

1. **Health (via gateway)** → `200`, `status: UP`
2. **Create order (new idempotency key)** → `201`, `status: RESERVED`
3. **Replay same request (idempotent)** → `200`, **same `orderId`**
4. **Get order by id** → `200`
5. **List my orders** → `200` array with the order

Each request has tests; check the **Test Results** tab and screenshot the green
assertions. Baseline: **8 requests / 19 assertions, 0 failed** for the saved
happy-path + lifecycle run.

### B3. Run the Failure demos folder

**Order Service → 2. Failure demos**:

- **Validation error (400)** → `400 Bad Request`
- **Missing X-Customer-Id (400)** → `400`
- **Unknown order (404)** → `404`
- **Line discount too large (400)** → `400`

Baseline: **4 requests / 9 assertions, 0 failed**.

> `Sold out (409)` needs `INVENTORY_STUB_REJECT_SKU=SKU2` and stub mode.
> `Inventory down (503)` needs http mode with inventory stopped.

### B4. Run the Lifecycle folder

**Order Service → 3. Lifecycle**:

- **Retry reservation (PENDING only)** → only meaningful for a `PENDING` order
- **Cancel order** → `200`, `status: CANCELLED`
- **Cancel again (idempotent)** → `200`, still `CANCELLED` (no error)

### B5. What to screenshot in Postman

- The request **URL + method + headers** (show `X-Customer-Id`, `Idempotency-Key`)
- The **response body** with `orderId`, `orderNumber`, `status`
- The **Test Results** tab showing all assertions pass
- Collection runner summary if you run the whole folder

---

## C. Screenshot checklist for the report

| # | Screenshot | Source |
|---|---|---|
| 1 | Docker stack all `Up` | `docker compose ps` |
| 2 | Health all `UP` | terminal or Postman |
| 3 | Create order `201 RESERVED` | Postman / evidence log |
| 4 | Idempotent replay same `orderId` | Postman / evidence log |
| 5 | Stock `5 -> 3` | inventory response |
| 6 | Outbox published | psql query |
| 7 | Notification `SENT` | notification API / logs |
| 8 | Cancel `CANCELLED` + stock back to `5` | terminal / Postman |
| 9 | Test Results all green | Postman |
| 10 | Evidence `run-*.txt` | evidence folder |

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| order health `500` right after start | service still starting, wait ~20 s |
| `INVENTORY_BASE_URL=127.0.0.1:...` | shell var overriding `.env`; clear it and `--force-recreate` |
| stock did not change | order-service is in `stub` mode; set `INVENTORY_MODE=http` |
| notification not `SENT` | `USER_SERVICE_TOKEN` expired or customer missing `contactEmail` |
| `docker compose restart` did not apply env | use `docker compose up -d --force-recreate <service>` |
