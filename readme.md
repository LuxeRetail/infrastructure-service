# infrastructure-service

Local development infrastructure and production deployment assets for the
LuxeRetail flash-sale project.

The local stack gives each service its own database and persistent volume.
Run `.\tools\start-local.ps1`, then
`python tools/integration-check.py --storefront-url http://localhost:3000`.

## Production

| Path | Purpose |
|---|---|
| `terraform/` | AWS stack: VPC, ECS Fargate, ALB/WAF, RDS, DynamoDB, SQS, Cognito, SES, IAM and alarms |
| `terraform-ec2/` | Low-cost single-host AWS stack: one EC2 instance running the Compose stack behind Caddy (~$49/month) |
| `deploy/ec2/` | Bootstrap script and Compose overrides used by `terraform-ec2` |
| `deploy/ec2/publish-ecr.sh` | Mirrors the host's running images to ECR (one repository per service) |
| `docs/production-readiness.md` | Deploy, rollback, inventory cutover, secrets rotation and go-live checklist |
| `docs/disaster-recovery.md` | RTO/RPO, RDS/DynamoDB restore, region rebuild and game days |
| `docs/devsecops.md` | CI/CD: SonarCloud, gitleaks, Trivy, CodeQL, dependency review, image scans |
| `docs/viva-evidence.md` | Demo script, console tour and evidence index for the single-host deployment |
| `tools/aws-viva-evidence.py` | Collects the live evidence pack (AWS inventory + docker/health over SSM) |
| `tools/scaffold-workflows.ps1` | Regenerates the per-repository GitHub Actions workflows |

The ECS Terraform module is credential-ready and has passed `terraform fmt` and
`terraform validate`, but it has **not** been planned or applied against an AWS
account yet. See `terraform/README.md` for the bootstrap order. `terraform-ec2`
is the demo/low-cost alternative; see `terraform-ec2/README.md`.

## CI/CD

`tools/scaffold-workflows.ps1` is the single source of truth for the GitHub
Actions workflows in the seven application repositories. Re-run it after
changing a shared workflow:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File tools\scaffold-workflows.ps1
```

Each Java service and the frontend gets:

- `ci.yml` – build + tests, JaCoCo coverage (Java), SonarCloud analysis.
- `security.yml` – gitleaks, Trivy filesystem/Terraform scans (table + SARIF),
  CodeQL, dependency review, `npm audit` for the frontend.
- `deploy.yml` – image build, Trivy deploy gate, ECS revision and smoke test.

SonarCloud turns on automatically once `SONAR_TOKEN` (secret) and
`SONAR_ORGANIZATION` (variable) exist in the repository. Details and the full
secret/variable list are in `docs/devsecops.md`.

## Services

| Service | Port | Purpose |
|---|---|---|
| postgres | 5432 | order-service database (`orders`) |
| user-db | 8002 | User-only DynamoDB Local |
| product-db | 8000 | Product-only DynamoDB Local |
| inventory-db | 8003 | Inventory-only DynamoDB Local |
| notification-db | 8004 | Notification-only DynamoDB Local |
| elasticmq | 9324 | SQS-compatible queue (outbox events) |
| api-gateway | 8080 | single entry point for all REST APIs |
| frontend | 3000 | Next.js storefront (server-side gateway client) |

> ElasticMQ's Docker images **do not include a web UI**, so there is no UI on
> 9325. Use `tools/queue-peek.py` (below) to inspect messages.

## Run

```bash
docker compose up --build -d
docker compose ps
```

The storefront is served at http://localhost:3000 and calls the gateway from its
own server process; the browser never receives a service JWT.

On a fresh volume, PostgreSQL runs Order's `../order-service/db-init/01-create-databases.sql`
to create the `orders` database. Order Service then applies its own Flyway migrations.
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

## Separate service databases

Each NoSQL service has an independent DynamoDB Local container and named volume:
`user-db-data`, `product-db-data`, `inventory-db-data`, and `notification-db-data`.
Each database sits on its own Docker bridge network; only its owning application,
its database browser and (for Product) its migration runner join that network.
Services still communicate by HTTP/events over the application network. Order keeps
its `orders` PostgreSQL database. The gateway has no database.

Run `docker compose --profile db-ui up -d user-db-admin product-db-admin inventory-db-admin notification-db-admin`
to open separate database browsers: User http://localhost:8012, Product http://localhost:8001,
Inventory http://localhost:8013 and Notification http://localhost:8014.

Existing local data was migrated to the service-owned databases and record contents
were verified before retiring the shared database. The normal Compose stack contains
only the four independent DynamoDB instances and Order's PostgreSQL instance.

Verified on 12 December 2026: 172 existing records across 16 tables were copied and
compared before retiring the shared database. The full gateway checkout/cancellation
check passed with separate volume/network checks and database/backend restarts.
Evidence order: `bed7bbab-54d0-4ee4-807c-3100c1c9b5ac`.

## Communication regression checks

`tools/start-local.ps1` configures distinct read-only SERVICE identities for Product,
Order and Notification. Their tokens are supplied as `PRODUCT_USER_SERVICE_TOKEN`,
`ORDER_USER_SERVICE_TOKEN` and `NOTIFICATION_USER_SERVICE_TOKEN` in Compose.
Rerun the launcher when the local tokens expire; production credential renewal is external.

The broker uses `elasticmq.conf` plus a separate `queue-data` volume for persistent local messages.
Order's V4 Flyway migration adds durable outbox retry scheduling. Notification quarantines terminal
messages before source acknowledgement, with delayed retries and broker DLQ fallback.

After startup, run `python tools/communication-check.py` (`boto3` required). It checks missing/inactive
references, least-privilege service reads, dependency outages, persistent broker messages, outbox
recovery, malformed/duplicate events, dead-letter handling and concurrent reserve/cancel compensation.
These are local checks; simulated email does not verify SES delivery.
