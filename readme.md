# infrastructure-service

Local development infrastructure for the LuxeRetail flash-sale project.

## Services

| Service | Port | Purpose |
|---|---|---|
| postgres | 5432 | order-service database (`orders`) |
| dynamodb | 8000 | DynamoDB Local (customer/product/inventory/notification) |
| elasticmq | 9324 | SQS-compatible queue (outbox events) |
| api-gateway | 8080 | single entry point for all REST APIs |

> ElasticMQ's Docker images **do not include a web UI**, so there is no UI on
> 9325. Use `tools/queue-peek.py` (below) to inspect messages.

## Run

```bash
docker compose up --build -d
docker compose ps
```

The first run creates the `orders` database and applies Flyway migrations.
If the postgres volume already exists from an older schema, reset it once:

```bash
docker compose down -v
docker compose up --build -d
```

## Inspecting the outbox queue

```bash
pip install boto3
python tools/queue-peek.py
python tools/queue-peek.py --drain   # read + delete
```

The order-service outbox publisher relays order events (created/reserved/failed)
to the `order-events` queue. If the queue is empty, check
`docker compose logs order-service | findstr Published`.

### Service-to-service inventory calls

The order-service uses an in-process inventory **stub** by default
(`INVENTORY_MODE=stub`) so checkout works even when inventory-service is not
running. Switch to the real service with:

```bash
# in infrastructure-service/.env
INVENTORY_MODE=http
INVENTORY_BASE_URL=http://inventory-service:8083
```

The inventory-service batch reservation API (`POST /api/inventory/reservations`,
`POST /api/inventory/reservations/{reservationId}/release`) is implemented on the
`feature/inventory-api` branch; check it out before running the combined stack:

```bat
git -C ..\inventory-service checkout feature\inventory-api
```

The API contract is in `order-service/docs/inventory-api-contract.md`.
For a local "sold out" demo use `INVENTORY_STUB_REJECT_SKU=SKU2` with stub mode.

## Combined checkout check (order + inventory + notification)

This verifies the full flash-sale path:
order -> inventory reservation -> transactional outbox -> SQS -> notification -> DynamoDB.

1. Start the stack with HTTP inventory mode and the notification consumer on
   (see `.env.example`):

   ```bat
   set INVENTORY_MODE=http
   set NOTIFICATION_CONSUMER_ENABLED=true
   docker compose up -d --build
   docker compose ps
   ```

2. Give the notification service a user-service token (it calls
   `GET /api/users/customers/{id}`). Mint one and put it in `.env` as
   `USER_SERVICE_TOKEN`:

   ```powershell
   $t = Invoke-RestMethod -Method Post -Uri http://localhost:8080/api/users/auth/dev-token `
     -ContentType application/json -Body '{"subject":"notification-service","roles":["ADMIN"]}'
   $t.accessToken
   ```

3. Run the repeatable check (it creates a customer and seed stock, then verifies
   reserve, release and all three notifications):

   ```bat
   powershell -ExecutionPolicy Bypass -File tools\combined-check.ps1
   ```

   Expected tail: `RESULT: ALL CHECKS PASSED`.

| What it checks | Expected |
|---|---|
| Order checkout | `201 RESERVED`, real `reservationId` |
| Idempotent replay | same `orderId` |
| Inventory stock | available `5 -> 3` |
| Outbox -> SQS | `OrderCreated` + `OrderReserved` published |
| Notification | `OrderCreated` / `OrderReserved` deliveries `SENT` |
| Cancel | `CANCELLED`, stock back to `5` |
| Cancel notification | `OrderCancelled` delivery `SENT` |

> The inventory-service creates its DynamoDB tables on startup. If it exits
> once with a DynamoDB `ApiCallTimeoutException` while every other JVM is also
> starting, it is restarted automatically (`restart: on-failure`); you can also
> run `docker compose up -d inventory-service` manually.

## Database cheatsheet

```bash
docker compose exec postgres psql -U luxeretail -d orders -c "select order_number, status from orders;"
docker compose exec postgres psql -U luxeretail -d orders -c "select event_type, published_at from order_outbox;"
```
