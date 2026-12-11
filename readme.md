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
(`INVENTORY_MODE=stub`) so checkout works before the inventory-service exposes
its reservation API. Switch to the real service with:

```bash
# in infrastructure-service/.env
INVENTORY_MODE=http
INVENTORY_BASE_URL=http://inventory-service:8083
```

The API contract is in `order-service/docs/inventory-api-contract.md`.
For a local "sold out" demo use `INVENTORY_STUB_REJECT_SKU=SKU2` with stub mode.

## Database cheatsheet

```bash
docker compose exec postgres psql -U luxeretail -d orders -c "select order_number, status from orders;"
docker compose exec postgres psql -U luxeretail -d orders -c "select event_type, published_at from order_outbox;"
```
