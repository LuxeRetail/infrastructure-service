# LuxeRetail production infrastructure

Terraform root module for the production stack in `ap-southeast-2` (Sydney).
It provisions the network, data stores, identity, containers, ingress and
observability for all seven services in this workspace.

This module is **credential-ready but has not been applied**: the machine that
produced it has no AWS credentials, Terraform binary or budget approval. Run
`terraform plan` from a workstation with the prerequisites below and review the
diff before `apply`.

## What is created

| Area | Resources |
| --- | --- |
| Network | VPC, public/app/data subnets in 2 AZs, NAT, VPC endpoints for ECR, logs, Secrets Manager, SQS, S3 and DynamoDB, flow logs |
| Ingress | Public ALB, optional WAF (managed rules + 2,000 req/5 min per IP), TLS 1.3 policy, Route 53 alias records |
| Compute | ECS Fargate cluster, one service and task definition per app, Cloud Map namespace `luxeretail.local`, Application Auto Scaling |
| Data | RDS PostgreSQL 16 Multi-AZ for order-service, DynamoDB tables for user/product/inventory/notification, SQS `order-events` + DLQ |
| Identity | Cognito user pool, Hosted UI domain, web client (code flow + secret), M2M client (client credentials), groups `ADMIN`/`STAFF`/`CUSTOMER`, resource servers |
| Messaging | SES sender identity, SNS alarm topic |
| Security | Per-service task roles with least-privilege DynamoDB/SQS/SES policies, Secrets Manager for the DB password and Cognito client secrets |
| Observability | CloudWatch log groups, container insights, alarms for ALB 5xx/latency/unhealthy targets, RDS CPU/storage/connections, DLQ depth, ECS CPU/memory |

The storefront is the default target on the app hostname. The Next.js server
calls the gateway over the private network. If `api_hostname` is set, the ALB
routes that hostname to the gateway for direct API clients; the browser never
talks to the gateway directly.

## Prerequisites

- Terraform 1.6 or newer (`terraform version`)
- AWS CLI v2 with a profile or SSO session that can create IAM, VPC, RDS,
  DynamoDB, ECS, Cognito, SES, WAF and Route 53 resources
- An approved monthly budget. A two-AZ stack with NAT, ALB, RDS Multi-AZ and
  Fargate is roughly **$300–500+/month** before traffic. Single-AZ and a single
  NAT gateway are cheaper but are not production settings.
- A public Route 53 zone, or a pre-issued ACM certificate in the same region
- A globally unique Cognito domain prefix
- SES production access (the default sandbox only sends to verified addresses)

## 1. Bootstrap remote state (once per account)

```bash
aws s3api create-bucket \
  --bucket luxeretail-terraform-state \
  --region ap-southeast-2 \
  --create-bucket-configuration LocationConstraint=ap-southeast-2

aws s3api put-bucket-versioning \
  --bucket luxeretail-terraform-state \
  --versioning-configuration Status=Enabled

aws s3api put-bucket-encryption \
  --bucket luxeretail-terraform-state \
  --server-side-encryption-configuration \
  '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'

aws s3api put-public-access-block \
  --bucket luxeretail-terraform-state \
  --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true

aws dynamodb create-table \
  --table-name luxeretail-terraform-locks \
  --attribute-definitions AttributeName=LockID,AttributeType=S \
  --key-schema AttributeName=LockID,KeyType=HASH \
  --billing-mode PAY_PER_REQUEST \
  --region ap-southeast-2
```

## 2. Configure and plan

```bash
cd infrastructure-service/terraform
cp terraform.tfvars.example terraform.tfvars
cp backend.hcl.example backend.hcl
# edit both files

terraform init -backend-config=backend.hcl
terraform fmt -check -recursive
terraform validate
terraform plan -out=tfplan
```

`app_hostname` and `cognito_domain_prefix` are required. Provide either
`acm_certificate_arn` or `route53_zone_name`; with neither, the ALB stays
HTTP-only and the `https_enabled` output is `false` — do not run that in
production.

## 3. Publish the first images

ECS needs an image in every repository before the services can start. Build and
push `latest` (or set `image_tags`) before the first apply:

```bash
aws ecr get-login-password --region ap-southeast-2 \
  | docker login --username AWS --password-stdin <account>.dkr.ecr.ap-southeast-2.amazonaws.com

docker build -t <account>.dkr.ecr.ap-southeast-2.amazonaws.com/luxeretail-prod/order-service:latest order-service
docker push <account>.dkr.ecr.ap-southeast-2.amazonaws.com/luxeretail-prod/order-service:latest
```

Repeat for the other services. `terraform output ecr_repository_urls` lists the
repositories after the apply; the repository names are deterministic
(`<project>-<environment>/<service>`).

## 4. Apply

```bash
terraform apply tfplan
```

After the apply:

1. Confirm the ACM certificate is issued and `terraform output https_enabled`
   is `true`.
2. Open `terraform output app_url` and verify `/api/health` returns `{"status":"ok"}`.
3. Confirm Cognito has the expected domain and clients:
   `terraform output cognito_domain`, `cognito_web_client_id`,
   `cognito_m2m_client_id`.
4. Verify the SES sender identity (check the inbox for the verification email).
5. Create the first administrator in Cognito and add it to the `ADMIN` group:
   ```bash
   aws cognito-idp admin-create-user --user-pool-id <pool-id> --username admin@example.com
   aws cognito-idp admin-add-user-to-group --user-pool-id <pool-id> --username admin@example.com --group-name ADMIN
   ```
6. Run the order-service database migration task before the first deploy, or
   let the deploy workflow do it (see `docs/production-readiness.md`).

## 5. Database migrations

RDS is private. Run migrations as an ECS task in the application subnets:

```bash
aws ecs run-task \
  --cluster "$(terraform output -raw ecs_cluster_name)" \
  --task-definition luxeretail-prod-order-migration \
  --launch-type FARGATE \
  --network-configuration 'awsvpcConfiguration={subnets=[<subnet-ids>],securityGroups=[<sg-ids>],assignPublicIp=DISABLED}' \
  --overrides '{"containerOverrides":[{"name":"order-service","command":["java","-jar","/app/app.jar","--migrate=status"]}]}'
```

The deploy workflow runs `--migrate` (up) automatically and waits for the task
to exit with code 0 before updating the service.

## 6. CI/CD contract

The module publishes deployment values to SSM under
`/<project>/<environment>/ecs/`:

| Parameter | Purpose |
| --- | --- |
| `cluster` | ECS cluster name |
| `subnets` | Comma-separated private subnet IDs |
| `security_groups` | Comma-separated app + order security group IDs |
| `migration_family` | Task definition family for order Flyway migrations |
| `alb_dns_name` | ALB DNS name for smoke tests |

GitHub Actions authenticates with OIDC. Create the deploy role in the account
with a trust policy for `token.actions.githubusercontent.com` and permissions
for ECR push, ECS register/update/run-task, `iam:PassRole` on the two ECS roles,
SSM read and CloudWatch Logs read. Store the role ARN as the
`AWS_DEPLOY_ROLE_ARN` secret in each repository and set `AWS_REGION`,
`SSM_PREFIX`, `ECR_REPOSITORY` and `ECS_SERVICE` as repository variables.

## 7. Inventory cutover

The Terraform module creates the ECS inventory-service and its DynamoDB tables.
It does **not** migrate existing stock from the legacy DynamoDB table behind the
old API Gateway/SigV4 endpoint. Follow the staged cutover in
`docs/production-readiness.md`: stop legacy writers, export/import stock, switch
`INVENTORY_MODE` and `INVENTORY_SIGNING_ENABLED`, verify, then decommission the
legacy stack.

## 8. Teardown

`alb_deletion_protection`, `dynamodb_deletion_protection` and the RDS
`deletion_protection` are all enabled. To destroy a non-production copy, set
all three to `false`, apply, then `terraform destroy`. RDS also takes a final
snapshot; delete it manually if it is no longer needed.

## Known limitations

- Task-definition container definitions are managed by the deploy workflows
  after the first apply (`ignore_changes`). Change environment variables or
  secrets in this module, then replace the task definition and redeploy; see
  the runbook.
- Cognito uses Cognito's default email sender. Move it to SES later if the
  verification volume grows.
- There is no Aurora/global database or multi-region failover. See
  `docs/disaster-recovery.md` for the recovery targets and manual steps.
