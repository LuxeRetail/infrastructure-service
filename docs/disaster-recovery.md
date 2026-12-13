# Disaster recovery runbook

Recovery objectives for the single-region production stack:

| Scenario | RTO | RPO | Mechanism |
| --- | --- | --- | --- |
| Single task failure | < 5 min | 0 | ECS replaces the task; ALB removes unhealthy targets |
| Single AZ failure | < 15 min | 0 | Multi-AZ RDS, tasks in two AZs, ALB cross-zone |
| RDS instance failure | < 30 min | < 5 min | Multi-AZ automatic failover |
| RDS data corruption | 2–4 h | <= 5 min (PITR) | Restore to a point in time, repoint the service |
| DynamoDB table deletion | 1–2 h | <= 5 min | Point-in-time recovery restore |
| Region-wide failure | 4–8 h | <= 24 h | Rebuild from Terraform + backups in the secondary region |
| Cognito regional outage | depends on AWS | 0 | Existing JWTs remain valid until expiry; new logins fail |

The stack is intentionally single-region. Multi-region active/active is out of
scope for this release; the region rebuild is a documented manual procedure.

## 1. Backups

| Store | Configuration | Retention |
| --- | --- | --- |
| RDS PostgreSQL | Automated backups, `backup_retention_period` (default 7 days), Multi-AZ | 7 days |
| RDS | Final snapshot on delete | until manually removed |
| DynamoDB | Point-in-time recovery on every table | 35 days |
| DynamoDB | On-demand backups before cutovers/migrations | manual |
| SQS | DLQ retains failed messages | 14 days |
| ECR | Last 30 images per repository | rolling |
| Terraform state | S3 versioning + SSE | indefinite |

Verify monthly:

```bash
aws rds describe-db-instances --db-instance-identifier luxeretail-prod-orders \
  --query 'DBInstances[0].LatestRestorableTime'
aws dynamodb describe-continuous-backups --table-name products \
  --query 'ContinuousBackupsDescription.PointInTimeRecoveryDescription'
aws s3api list-object-versions --bucket luxeretail-terraform-state --max-items 5
```

## 2. Restore RDS PostgreSQL

1. Identify the target time (UTC) just before the bad change.
2. Restore to a new identifier in the same subnet group and security group:
   ```bash
   aws rds restore-db-instance-to-point-in-time \
     --source-db-instance-identifier luxeretail-prod-orders \
     --target-db-instance-identifier luxeretail-prod-orders-restore \
     --restore-time 2026-12-13T10:00:00Z \
     --db-subnet-group-name luxeretail-prod-orders \
     --vpc-security-group-ids <rds-sg-id> \
     --no-publicly-accessible
   ```
3. Wait for `available`, then validate with a one-off ECS task:
   `--migrate=info` and a read-only query.
4. Rename the instance (or update `SPRING_DATASOURCE_URL`) and redeploy
   order-service. Prefer updating the Terraform variable or the task definition
   over editing a running task.
5. Run `--migrate=validate` before resuming traffic.
6. Keep the old instance stopped for the investigation, then delete it.

Data written after the restore point is lost. Reconcile orders from the SQS DLQ
and the `order-events` topic if the gap is material.

## 3. Restore DynamoDB

```bash
# Point in time
aws dynamodb restore-table-to-point-in-time \
  --source-table-name products \
  --target-table-name products-restore \
  --restore-date-time 2026-12-13T10:00:00Z

# Or from an on-demand backup
aws dynamodb restore-table-from-backup \
  --target-table-name products-restore \
  --backup-arn <backup-arn>
```

Validate row counts and a sample of SKUs, then swap the table name. Because the
application reads table names from environment variables, update the task
definition (Terraform `locals.tf`) and redeploy rather than writing to both
tables.

Apply the same procedure to `customers`, `auth_principals`, `stock`,
`stock_reservations` and `notification_deliveries`. Restore the user tables
together: `auth_principals`, `role_assignments` and `customers` must be
consistent, or logins and role checks will break.

## 4. Region rebuild

The module is region-parameterised but the backend, Cognito domain, SES identity,
ACM certificate and Route 53 records are regional. A rebuild is:

1. Pick the secondary region and create a new state key (for example
   `dr/terraform.tfstate`) with the same bucket/lock table.
2. Copy the latest RDS snapshot and DynamoDB backups to the secondary region.
3. Apply the stack with `aws_region`, hostnames and a new
   `cognito_domain_prefix`.
4. Restore RDS from the copied snapshot and DynamoDB from backups.
5. Deploy the last known-good image tags (`terraform output` from the primary
   state or the ECR image list).
6. Update DNS: lower the app record TTL in advance, then switch the alias to the
   new ALB once smoke tests pass.
7. Users must log in again because the Cognito user pool is new. Export users
   from the primary pool with `aws cognito-idp list-users` and import them, or
   accept a support-assisted migration.

Practice this at least twice a year with a non-production hostname.

## 5. Cognito outage

- Access tokens remain valid until expiry (60 minutes), so existing sessions can
  continue until then.
- New logins and token refreshes fail while Cognito is unavailable. The
  storefront shows the login error page; catalog browsing may still work if
  public reads do not require a token.
- Do not switch `AUTH_MODE` to `local` in production. The local JWT decoder is a
  development-only path.
- If the outage is prolonged, communicate the status and keep the gateway
  running; internal service-to-service calls use client credentials and are
  affected in the same way.

## 6. SQS backlog and DLQ

1. Alarm `order-events-dlq` fires when the DLQ has messages.
2. Inspect a sample without deleting it:
   ```bash
   aws sqs receive-message --queue-url <dlq-url> --max-number-of-messages 5 \
     --message-attribute-names All
   ```
3. Fix the consumer or the event payload, then redrive:
   `aws sqs start-message-move-task --source-arn <dlq-arn> --destination-arn <queue-arn>`.
4. Check `notification_deliveries` for duplicate sends before replaying;
   deliveries are keyed by event and channel, so replays should be idempotent.

## 7. Deployment disaster

- ECS circuit breaker rolls back unhealthy deployments automatically.
- If a bad image passes health checks but fails functionally, redeploy the
  previous task-definition revision (see production-readiness rollback).
- If Terraform is mid-apply and fails, do not run another apply until the state
  is inspected. Use `terraform state list` / `terraform import` to reconcile, and
  prefer `-target` only to unblock the state, never as the final configuration.

## 8. Break-glass access

`enable_ecs_exec = false` by default. When enabled, it adds the ECS Exec
permissions to every task role, which is broader than day-to-day operations.
Enable it temporarily, use `aws ecs execute-command`, then set it back to
`false` and redeploy. Record who used it and why.

## 9. Game-day checklist

- [ ] Restore RDS to a scratch instance and run `--migrate=info`
- [ ] Restore one DynamoDB table from PITR and compare a sample of items
- [ ] Kill one ECS task and confirm replacement without errors
- [ ] Force an ALB health check failure and confirm the alarm fires
- [ ] Publish a bad image tag behind the circuit breaker and confirm rollback
- [ ] Redrive a synthetic message from the DLQ
- [ ] Verify the on-call channel receives an SNS test notification
- [ ] Time each step and update the RTO table above
