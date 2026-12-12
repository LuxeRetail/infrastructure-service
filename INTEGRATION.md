# Local five-service integration

From infrastructure-service in PowerShell, with Docker Desktop running:

```powershell
.\tools\start-local.ps1
python tools/integration-check.py
```

To also verify that saved data survives a database and backend restart:

```powershell
python tools/integration-check.py --base-url http://127.0.0.1:8080 --verify-restart
```

This option briefly stops the five backend services, restarts PostgreSQL and DynamoDB,
then starts the backends and checks their saved records through the gateway. Existing
containers, environment settings and named volumes are preserved. The default check does not restart anything.
Compose waits for DynamoDB's HTTP readiness before starting services that initialize tables.
The gateway's Docker profile refreshes DNS entries within five seconds to follow changed container addresses.

After the first successful build, use `.\tools\start-local.ps1 -SkipBuild`.
The startup command can take several minutes on the first build. It runs Maven tests inside Docker.
Python 3 is needed only for the integration check. No Java/Maven installation is needed on the host.
Use `--base-url http://localhost:PORT` for the check and `-BaseUrl` for the launcher if GATEWAY_PORT changes.

## Boundaries and communication

```mermaid
flowchart LR
  Client --> Gateway
  Gateway --> User
  Gateway --> Product
  Gateway --> Inventory
  Gateway --> Order
  Gateway --> Notification
  Order -->|HTTP authoritative SKU / price| Product
  Order -->|HTTP active customer + local JWT| User
  Order -->|HTTP reserve / release| Inventory
  Order -->|local transaction| Postgres[(Order PostgreSQL)]
  Postgres --> Outbox[Order outbox publisher]
  Outbox --> ElasticMQ[SQS / ElasticMQ]
  ElasticMQ --> Notification
  Notification -->|HTTP customer lookup + local JWT| User
  User --> UserDB[(User-owned DynamoDB tables)]
  Product --> ProductDB[(Product-owned DynamoDB tables)]
  Inventory --> InventoryDB[(Inventory-owned DynamoDB tables)]
  Notification --> NotificationDB[(Notification-owned DynamoDB tables)]
```

One DynamoDB Local process hosts separately owned tables. Sharing that local process does not give
services permission to read each other's tables. Services communicate through HTTP and events.
Only the integration evidence tool reads the Order outbox directly to verify event publication.

The launcher explicitly sets INVENTORY_MODE=http, regardless of a legacy stub setting in .env.
It starts database infrastructure, creates `orders` only if missing on an existing PostgreSQL volume,
applies Product's service-owned Java migrations, starts the HTTP services, then obtains a local-only
User Service JWT, restarts Order with authenticated customer lookup, and enables Notification's consumer. The token is passed to the notification container;
it is never printed or written to a file. Shell environment values are restored afterward.

Rerun the launcher when the token expires or after rebuilding User Service with a different JWT secret.
The local helper token currently uses ADMIN to match the existing User API contract. Production requires
service identity, least-privilege scopes and token renewal; this launcher does not configure AWS.
Notification's local profile simulates email delivery; SENT means a simulated local delivery was recorded.

## What the check proves

Each run creates test records and leaves them in the local databases for inspection.
It uses a unique SKU and never resets existing stock. It upserts the demo warehouse CMB-01.

1. All five service health endpoints are reachable through port 8080.
2. User creates a customer and an employee with a local authenticated request.
3. Product creates an employee-attributed category/product, adds and activates a unique variant,
   and resolves its sellable SKU and current price.
4. The client sends a deliberately forged price/name. Order validates the customer with User Service,
   independently resolves the authoritative Product snapshot, and calls the real Inventory HTTP adapter.
5. Stock falls from 5 to 3; replaying the same idempotency key creates no duplicate reservation.
6. OrderCreated and OrderReserved are published through the transactional outbox to ElasticMQ.
7. Notification consumes them, retrieves customer contact through User Service, and persists SENT records.
8. Cancelling the order releases stock back to 5 and produces an OrderCancelled notification.
9. Invalid User/Product/Inventory/Order requests return 400 through the gateway;
   User and Notification protected endpoints reject missing authentication.
10. Stale stock versions, adjustments below reserved quantities and unavailable multi-item carts
    are rejected without changing stock. Repeated cancellation does not release units twice.
11. With `--verify-restart`, updated Product prices, Inventory quantities/versions, cancelled Order
    snapshots, User customer records and Notification deliveries survive database/backend restarts.

## Current limits and next integration work

- Order now resolves item prices/names through Product and active customer status through User.
  Idempotent replay retains the original SQL snapshot. Discount, shipping and tax policy validation
  remains separate work; these request inputs are not yet a server-owned pricing policy.
- Product's employeeId and Order's X-Customer-Id are caller supplied. Passing IDs across services is
  a logical reference, not a cross-database foreign key or verified authenticated identity.
- Gateway routing does not provide a uniform authorization policy. Product, Inventory and Order
  endpoints remain unauthenticated in this local milestone; do not expose them publicly.
- Failed Inventory release now returns 503 and keeps Order unchanged, allowing explicit cancellation
  retry against Inventory's idempotent release endpoint. Automatic compensation retry, saga concurrency
  hardening and reservation expiry remain future work.
- Product has explicit migrations, Order uses Flyway, and the fetched User/Inventory/Notification
  implementations initialize local tables at startup. Do not assume all services share a migration runner.
- Frontend integration, payment, Cognito, deployment and real email delivery are separate milestones.

## Inspect results

- Gateway: http://localhost:8080
- Product direct: http://localhost:8083
- PostgreSQL browser: `docker compose --profile db-ui up -d adminer`, then
  http://localhost:8086/?pgsql=postgres&username=luxeretail&db=orders . Choose PostgreSQL,
  server postgres, username luxeretail, password local-orders, database orders (or your .env credentials).
- DynamoDB UI: `docker compose --profile db-ui up -d dynamodb-admin`, then http://localhost:8001
- Logs: `docker compose logs --tail 100 order-service inventory-service notification-service`
- Full catalog requests: `../product-service/api-client/product-service.http`
- Stack API requests: `api-client/integration.http`

Do not delete volumes to fix startup. The launcher preserves the existing volumes and creates only a
missing logical Order database. Product migrations are explicit; Compose does not define product tables.
