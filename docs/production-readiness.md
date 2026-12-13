# Production readiness runbook

This runbook covers the path from a green local stack to a production deploy,
the inventory cutover, rollback and the recurring operational checks. It assumes
the infrastructure in `infrastructure-service/terraform` has been applied.

## 1. Environments and artifact flow

| Stage | Where | Purpose |
| --- | --- | --- |
| Local | `infrastructure-service/compose.yaml` | Full stack, DynamoDB Local, ElasticMQ, local JWT |
| CI | GitHub Actions `ci.yml` per repo | Build, lint, unit/integration tests, container build |
| Production | ECS Fargate + ALB + Cognito | Immutable image tags, private services |

A release is a commit-SHA image tag. Every service repository owns its image and
its deploy workflow. Terraform owns networking, data stores, identity, the ECS
service shape and the baseline task definition. The deploy workflow registers a
new task-definition revision with the new image and updates the service with the
circuit breaker enabled.

Required repository configuration:

| Name | Kind | Example |
| --- | --- | --- |
| `AWS_DEPLOY_ROLE_ARN` | secret | `arn:aws:iam::123456789012:role/luxeretail-github-deploy` |
| `AWS_REGION` | variable | `ap-southeast-2` |
| `SSM_PREFIX` | variable | `/luxeretail/prod/ecs` |
| `ECR_REPOSITORY` | variable | `luxeretail-prod/order-service` |
| `ECS_SERVICE` | variable | `order-service` (the ECS service name) |
| `TASK_FAMILY` | variable | `luxeretail-prod-order-service` (defaults to `ECS_SERVICE` if omitted) |
| `CONTAINER_NAME` | variable | `order-service` (the container name inside the task definition) |
| `ECS_CLUSTER` | variable | `luxeretail-prod` (optional; read from SSM when empty) |
| `SMOKE_URL` | variable | `https://shop.example.com/api/health` (optional; frontend/gateway only) |

The OIDC trust policy must restrict `token.actions.githubusercontent.com:sub` to
the repository and branch, for example
`repo:your-org/order-service:ref:refs/heads/main`.

## 2. Pre-deploy checks

1. `ci.yml` is green on the commit being deployed.
2. The image exists in ECR with the commit-SHA tag.
3. `terraform plan` is clean for the infrastructure changes in the release.
4. No `SecureString` values were added to task definitions in plaintext.
5. For order-service: the Flyway migration is backward compatible with the
   currently running version (expand/contract pattern).
6. The change does not require a new `INVENTORY_*` switch or table.

## 3. Deploy sequence

### Normal service

`deploy.yml` performs:

1. Build and push `<repo>:<sha>` and `<repo>:latest`.
2. Describe the current task definition, replace only the image of the target
   container, register a new revision.
3. `aws ecs update-service --task-definition <new-revision>`.
4. `aws ecs wait services-stable`.
5. Smoke test the public endpoint (frontend/gateway) or the internal health
   endpoint through a one-off task for private services.

The ECS deployment circuit breaker rolls back automatically if the new tasks do
not become healthy.

### Configuration or Terraform change

Terraform owns the baseline task definitions (environment, secrets, health and
logging). The ECS service deliberately ignores `task_definition`, so Terraform
does not undo a deploy workflow's pinned image. After `terraform apply` changes
a container definition:

1. Find the new revision that Terraform registered:
   ```bash
   aws ecs describe-task-definition --task-definition "$TASK_FAMILY" \
     --query 'taskDefinition.revision' --output text
   ```
2. Point the service at it, or re-run `deploy.yml` with `image_tag=latest`.
   Terraform's revision uses `image_tags` (default `latest`), which the deploy
   workflow keeps in sync with the last successful build.
3. Wait for `services-stable` and run the smoke tests.

Never edit a running task definition in the console; the next deploy would copy
the console state and silently drop the Terraform change.

### First product-service deployment

Terraform creates the catalog tables, but the product migration history is
empty. Run the product migration task once after the first apply (or use
`aws ecs run-task` with the product task definition and container override
`command: ["--migrate"]`). The migrations are idempotent and validate the key
schema; skipping them leaves `product_schema_migrations` empty.

### Order service (database migration first)

Deploy order-service only after the migration task succeeds:

1. Optionally dry-run the migration task by overriding the command with
   `--migrate=validate` (the task definition's default command is `--migrate`).
2. Run the migration task from the `order_migration` family with the new image;
   it exits 0 only when Flyway applied or verified the schema.
3. Wait for the task to stop with exit code 0.
4. Register the new order-service task-definition revision and update the
   service.

Never start the new application version against an unmigrated schema. The
application sets `FLYWAY_ENABLED=false` in production for exactly this reason.

### Migration task command

```bash
CLUSTER=$(aws ssm get-parameter --name "$SSM_PREFIX/cluster" --query Parameter.Value --output text)
SUBNETS=$(aws ssm get-parameter --name "$SSM_PREFIX/subnets" --query Parameter.Value --output text)
SGS=$(aws ssm get-parameter --name "$SSM_PREFIX/security_groups" --query Parameter.Value --output text)
FAMILY=$(aws ssm get-parameter --name "$SSM_PREFIX/migration_family" --query Parameter.Value --output text)

TASK=$(aws ecs run-task \
  --cluster "$CLUSTER" \
  --task-definition "$FAMILY" \
  --launch-type FARGATE \
  --network-configuration "awsvpcConfiguration={subnets=[$SUBNETS],securityGroups=[$SGS],assignPublicIp=DISABLED}" \
  --overrides '{"containerOverrides":[{"name":"order-service","command":["--migrate"]}]}' \
  --query 'tasks[0].taskArn' --output text)

aws ecs wait tasks-stopped --cluster "$CLUSTER" --tasks "$TASK"
aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$TASK" \
  --query 'tasks[0].containers[0].exitCode' --output text
```

## 4. Rollback

Automatic: the circuit breaker reverts a failed ECS deployment.

Manual, fast path:

1. Find the previous stable task-definition revision (the one the service used
   before the deploy).
2. `aws ecs update-service --cluster ... --service ... --task-definition <old-revision>`.
3. Wait for stability and run the smoke tests.

Database rollback policy: migrations are forward-only. A bad migration is fixed
with a new migration that is compatible with the previous application version.
Restoring an RDS snapshot is a last resort and requires accepting data loss;
follow `docs/disaster-recovery.md`.

## 5. Inventory cutover (single source of truth)

Target state: `inventory-service` on ECS is the only stock writer. The legacy
API Gateway + SigV4 inventory endpoint is retired.

Order of operations:

1. **Freeze** legacy writers. Disable the old inventory admin clients or put the
   legacy API in maintenance mode. Record the freeze time.
2. **Snapshot** the legacy stock table:
   ```bash
   aws dynamodb create-backup \
     --table-name <legacy-stock-table> \
     --backup-name "inventory-cutover-$(date +%Y%m%d%H%M)"
   ```
3. **Export/import** stock into the new `stock` table (`sku` HASH,
   `location_id` RANGE). Use `infrastructure-service/tools/dynamo-migrate.py`
   or an equivalent scan/write job. Verify:
   - every legacy SKU exists in the new table;
   - per-SKU quantity matches;
   - `inventory_locations` contains the default location (`CMB-01` or the value
     in `INVENTORY_DEFAULT_LOCATION`).
4. **Point order-service at the new inventory** by deploying with:
   - `INVENTORY_MODE=http`
   - `INVENTORY_BASE_URL=http://inventory-service.luxeretail.local:8083`
   - `INVENTORY_SIGNING_ENABLED=false`
5. **Verify** on a staging order: reserve, confirm, cancel, and check that stock
   returns to the expected level. Confirm the order-service logs show calls to
   the inventory-service host, not `execute-api`.
6. **Unfreeze** writes in the new system and monitor `stock_reservations` and
   inventory 5xx for at least one business day.
7. **Decommission** the legacy API Gateway stage, SigV4 keys/roles, and the
   legacy table after the agreed retention window (keep a DynamoDB backup).

Do not run both writers. If a step fails before step 6, roll order-service back
to the previous task definition (legacy mode) and keep the freeze in place.

## 6. Secrets and credential rotation

| Secret | Owner | Rotation |
| --- | --- | --- |
| RDS password | Terraform `random_password` + Secrets Manager | Update the secret, then the DB password, then force a new order-service deployment |
| Cognito web client secret | Terraform | `terraform apply -replace=aws_cognito_user_pool_client.web` then redeploy frontend |
| Cognito M2M client secret | Terraform | `terraform apply -replace=aws_cognito_user_pool_client.m2m` then redeploy product/order/notification |
| Legacy SigV4 keys | Legacy stack | Revoke at decommission |

No application reads static AWS keys. ECS task roles and Cognito client
credentials are the only AWS identities in production.

## 7. Smoke tests

Run after every deploy and after any rollback:

```bash
APP=$(terraform -chdir=infrastructure-service/terraform output -raw app_url)

curl -fsS "$APP/api/health"
curl -fsS "$APP/" | grep -q "LuxeRetail"
curl -fsS "$APP/products" | grep -q "<title"
curl -fsS -o /dev/null -w '%{http_code}' "$APP/api/auth/login"   # 302/303 to Cognito
```

Authenticated flow (manual or Playwright later):

1. Log in through Cognito as a customer.
2. Open a product, add it to the cart, check out.
3. Confirm the order appears in `/account` and the confirmation email arrives.
4. Cancel the order and confirm the stock reservation is released.

Admin flow:

1. Log in as `ADMIN`, create/publish a product and a variant.
2. Confirm the storefront shows the new product within the cache window.

## 8. Monitoring and alerts

`monitoring.tf` creates SNS alarms for:

- ALB 5xx and gateway target 5xx
- gateway p95 latency above 2 s
- unhealthy frontend/gateway targets
- RDS CPU above 80%, free storage below 10 GiB, connections above 80
- `order-events` DLQ depth >= 1
- ECS CPU above 85% and memory above 90% for 15 minutes

Wire the SNS topic to the on-call channel (`alert_email`) and verify a test
alarm. CloudWatch Logs retention is 30 days by default.

## 9. Go-live checklist

- [ ] `terraform plan` reviewed and applied with HTTPS enabled
- [ ] ACM certificate issued; HTTP redirects to HTTPS
- [ ] WAF attached; managed rules in count/block mode as agreed
- [ ] Cognito groups and first admin created
- [ ] SES identity verified and out of the sandbox
- [ ] Order migration task exits 0
- [ ] Frontend `/api/health` returns ok through the ALB
- [ ] Storefront catalog and checkout work end to end
- [ ] Inventory cutover complete; legacy writers disabled and decommissioned
- [ ] Alarms deliver to the on-call channel
- [ ] Backups and restore procedure tested (see disaster recovery)
- [ ] Rollback rehearsed on staging
- [ ] Least-privilege review of GitHub OIDC trust policies

## 10. Cost controls

Main cost drivers: NAT gateway data processing, ALB, RDS Multi-AZ, Fargate task
hours, and DynamoDB on-demand throughput.

- Keep `single_nat_gateway = true` only for staging; production should use one
  NAT per AZ for availability.
- Scale non-production to one task per service and `db.t4g.micro`.
- Use ECR lifecycle policies (already configured) and CloudWatch retention.
- Review Cost Explorer weekly and set an AWS Budget alarm at 80% of the approved
  monthly figure.
