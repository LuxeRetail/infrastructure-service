# infrastructure-service

Local development infrastructure for the LuxeRetail flash-sale project.

For the current five-service startup and validation workflow, see [INTEGRATION.md](INTEGRATION.md).
Run `.\tools\start-local.ps1`, then `python tools/integration-check.py`.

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
For an existing PostgreSQL volume, the startup launcher creates only the missing `orders` database.
It preserves existing data; do not delete volumes for this integration.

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

1. Configure `.env` (git-ignored). Copy the example and set the values there —
   **do not use `set` in CMD**, because Windows shell variables override `.env`:

   ```bat
   copy .env.example .env
   ```

   Required values in `.env`:

   ```
   INVENTORY_MODE=http
   INVENTORY_BASE_URL=http://inventory-service:8083
   NOTIFICATION_CONSUMER_ENABLED=true
   USER_SERVICE_TOKEN=<minted token, see step 2>
   ```

   If you previously exported any of these with `set`, clear them so `.env`
   wins:

   ```bat
   set "INVENTORY_MODE="
   set "INVENTORY_BASE_URL="
   set "NOTIFICATION_CONSUMER_ENABLED="
   set "USER_SERVICE_TOKEN="
   ```

   Then start the stack and confirm the order-service really points at the
   inventory service:

   ```bat
   docker compose up -d --build
   docker compose exec order-service sh -c "env | grep INVENTORY"
   ```

   The output must show `INVENTORY_MODE=http` and
   `INVENTORY_BASE_URL=http://inventory-service:8083`. If it shows
   `127.0.0.1:...` or `stub`, a shell variable is still overriding `.env`;
   clear it and run `docker compose up -d --force-recreate order-service`.
   `docker compose restart` does **not** pick up new environment values.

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
