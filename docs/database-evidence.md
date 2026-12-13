# Database evidence (database-per-service)

Every service owns its data. There are no shared databases and no cross-service
foreign keys: an order stores `customer_id`, not a foreign key into the user
tables, exactly as it would with a separate RDS instance and separate DynamoDB
tables in production.

The demo runs all five databases **on the same EC2 host** as containers:

| Service | Engine | Database / container | Port on host |
|---|---|---|---|
| `order-service` | PostgreSQL 16 (`postgres:16-alpine`) | `orders` / `luxeretail-postgres-1` | 5432 |
| `user-service` | DynamoDB Local (`amazon/dynamodb-local:2.6.1`) | `luxeretail-user-db-1` | 8002 |
| `product-service` | DynamoDB Local | `luxeretail-product-db-1` | 8000 |
| `inventory-service` | DynamoDB Local | `luxeretail-inventory-db-1` | 8003 |
| `notification-service` | DynamoDB Local | `luxeretail-notification-db-1` | 8004 |

DynamoDB Local speaks the real DynamoDB API (including transactions, GSIs and
condition expressions), so the application code is identical to a real
DynamoDB deployment. The only difference is the endpoint URL on the host.

## PostgreSQL - `order-service`

- Schema owner: `order-service/src/main/resources/db/migration/` (Flyway).
- Initial database creation: `order-service/db-init/01-create-databases.sql`.
- Volume: `postgres-data`; credentials: `POSTGRES_USER` / `POSTGRES_PASSWORD`
  in `/opt/luxeretail/.env`.
- Money is stored in **minor units** (`BIGINT` cents), never floating point.

### Entity relationship

```mermaid
erDiagram
    orders ||--o{ order_items : "order_id"
    orders ||--o{ order_addresses : "order_id"
    orders ||--o{ order_status_history : "order_id"
    orders ||--o{ order_outbox : "order_id"

    orders {
        uuid order_id PK
        varchar order_number UK "LR-2026-001000"
        varchar customer_id "user-service reference (no FK)"
        varchar status "PENDING..CONFIRMED"
        varchar currency "ISO-4217"
        bigint subtotal_minor
        bigint discount_minor
        bigint shipping_minor
        bigint tax_minor
        bigint total_minor
        varchar idempotency_key UK
        timestamptz created_at
        timestamptz updated_at
        varchar reservation_id "inventory-service reference"
    }
    order_items {
        uuid order_item_id PK
        uuid order_id FK
        int line_no "unique per order"
        varchar sku
        varchar product_id
        varchar product_name "snapshot"
        varchar variant_label
        bigint unit_price_minor
        int quantity "check > 0"
        bigint line_total_minor
        bigint line_discount_minor
    }
    order_addresses {
        uuid order_address_id PK
        uuid order_id FK
        varchar address_type "SHIPPING|BILLING"
        varchar recipient_name
        varchar email
        varchar phone_e164
        varchar line_1
        varchar line_2
        varchar city
        varchar region
        varchar postal_code
        varchar country_code
        timestamptz created_at
    }
    order_status_history {
        bigint history_id PK
        uuid order_id FK
        varchar from_status
        varchar to_status
        varchar reason
        timestamptz changed_at
    }
    order_outbox {
        uuid event_id PK
        uuid order_id
        varchar aggregate_type
        varchar event_type
        int schema_version
        jsonb payload
        timestamptz occurred_at
        timestamptz published_at "NULL = pending"
        int attempt_count
        text last_error
        timestamptz next_attempt_at
    }
```

### Table reference

| Table | Purpose | Key / constraints | Indexes |
|---|---|---|---|
| `orders` | Order header and totals | PK `order_id`; unique `order_number`, `idempotency_key`; checks on `status`, `currency` | `idx_orders_customer`, `idx_orders_status`, `idx_orders_created` |
| `order_items` | Line items snapshotted at purchase time | PK `order_item_id`; FK `order_id` (cascade); unique `(order_id, line_no)`; `quantity > 0` | `idx_order_items_order` |
| `order_addresses` | Shipping / billing snapshot | PK `order_address_id`; FK `order_id` (cascade); unique `(order_id, address_type)` | - |
| `order_status_history` | Auditable state transitions | PK `history_id`; FK `order_id` (cascade) | `idx_order_status_history_order` |
| `order_outbox` | Transactional outbox for SQS events | PK `event_id` | partial `idx_order_outbox_unpublished` where `published_at IS NULL` |

`order_outbox` is written in the **same transaction** as the order. A relay then
publishes the row to SQS and marks `published_at`; the partial index keeps that
poll cheap. This is the pattern behind "the order and its event cannot
disagree".

### Flyway history

| Version | Migration | Change |
|---|---|---|
| V1 | `V1__init.sql` | `orders`, `order_items`, `order_addresses`, `order_status_history`, `order_outbox` + indexes |
| V2 | `V2__add_reservation_id.sql` | `orders.reservation_id` (inventory saga reference) |
| V3 | `V3__add_line_discount.sql` | `order_items.line_discount_minor` |
| V4 | `V4__outbox_retry_schedule.sql` | `order_outbox.next_attempt_at` for retry backoff |

Flyway records these in `flyway_schema_history`, which is included in the
evidence so the marker itself can be shown in the viva.

## DynamoDB Local - one database per service

DynamoDB has no joins, so every access pattern is a table plus a key. The
composite keys below are the ones the code actually queries.

### `user-service` - port 8002

| Table | Partition key | Sort key | GSI | Used for |
|---|---|---|---|---|
| `auth_principals` | `principal_key` | - | `gsi_profile_id` | Login identity, password hash, role pointer |
| `roles` | `role_code` | - | - | Role catalogue |
| `role_permissions` | `role_code` | `permission_code` | - | Permission per role |
| `role_assignments` | `principal_key` | `scope_role_key` | - | Principal to role in a scope |
| `authorization_audit` | `principal_key` | `timestamp_event_key` | - | Authorisation decisions |
| `customers` | `customer_id` | - | `gsi_contact_email` | Customer profile |
| `customer_addresses` | `customer_id` | `address_id` | - | Address book |
| `customer_email_claims` | `email` | - | - | Email uniqueness claim |
| `employees` | `employee_id` | - | - | Staff accounts |

### `product-service` - port 8000

| Table | Partition key | Notes |
|---|---|---|
| `categories` | `category_id` | Category tree (parent id, slug) |
| `products` | `product_id` | Catalogue record, price in minor units |
| `product_variants` | `sku` | Finish/size variant, stock pointer |
| `product_schema_migrations` | `migration_id` | Dynamo migration ledger (V001-V004) |

### `inventory-service` - port 8003

| Table | Partition key | Sort key | Notes |
|---|---|---|---|
| `inventory_locations` | `location_id` | - | Warehouse / studio |
| `stock` | `sku` | `location_id` | On-hand and reserved counts |
| `stock_reservations` | `order_id` | `location_sku_key` | Reservation per order line |

### `notification-service` - port 8004

| Table | Partition key | Sort key | Notes |
|---|---|---|---|
| `notification_deliveries` | `event_id` | `channel_recipient_key` | Delivery status per event and channel |

## Capturing the evidence

From `infrastructure-service/` on a machine with the `luxeretail` AWS profile:

```powershell
python tools/aws-viva-evidence.py --profile luxeretail
```

The collector runs `psql` and throwaway `amazon/aws-cli` containers on the
instance over SSM and writes a timestamped pack:

| File | Contents |
|---|---|
| `db-inventory.md` | Presentation-ready tables: PostgreSQL schema, columns, row counts, samples; DynamoDB tables with keys, GSIs and item counts |
| `db-inventory.json` | The same data, machine-readable |
| `db-inventory.txt` | Raw SSM output: the host summary plus command status |
| `summary.md` / `checks.json` | PASS/FAIL, including "PostgreSQL orders schema migrated" and "DynamoDB tables created" |

The JSON payload is gzip+base64 encoded inside the SSM output so a large
catalogue cannot hit the 24,000-character command-output limit.

### Manual spot checks (SSM Session Manager)

```bash
# PostgreSQL: databases, tables, row counts, Flyway marker
sudo docker exec -e PGPASSWORD="$(sudo grep POSTGRES_PASSWORD /opt/luxeretail/.env | cut -d= -f2)" \
  luxeretail-postgres-1 psql -U luxeretail -d orders -c '\dt+'
sudo docker exec -e PGPASSWORD="$(sudo grep POSTGRES_PASSWORD /opt/luxeretail/.env | cut -d= -f2)" \
  luxeretail-postgres-1 psql -U luxeretail -d orders \
  -c 'select version, description, success from flyway_schema_history order by installed_rank;'

# DynamoDB Local: tables and item counts (real AWS CLI against the local endpoint)
for p in 8002 8000 8003 8004; do
  echo "== port $p"
  sudo docker run --rm --network host \
    -e AWS_ACCESS_KEY_ID=local -e AWS_SECRET_ACCESS_KEY=local -e AWS_DEFAULT_REGION=us-east-1 \
    amazon/aws-cli dynamodb list-tables --endpoint-url "http://127.0.0.1:$p"
done
```

### If the data must persist across a stack rebuild

The Compose volumes (`postgres-data`, `user-db-data`, `product-db-data`,
`inventory-db-data`, `notification-db-data`) survive
`docker compose down`; only `down -v` deletes them. `deploy/ec2/compose.prod.yaml`
keeps the same volume names.
