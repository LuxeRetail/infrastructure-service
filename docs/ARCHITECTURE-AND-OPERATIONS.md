# LuxeRetail on AWS: architecture, security, resilience and operations

Account `056582834163`, region `ap-southeast-2` (Sydney). All infrastructure is one CloudFormation stack, `luxeretail-prod`, built from `cloudformation/build.py`. The stack was updated with the backup, scaling, alarm, tracing, audit and frontend resources, and the live frontend bucket, CloudFront distribution and CloudTrail were imported into it rather than recreated.

The brief was written for Azure. Each Azure service has an AWS equivalent here:

| Azure | AWS used | Notes |
|---|---|---|
| Container Apps / AKS / App Service | ECS Fargate | One service per microservice, no servers to patch |
| API Management | API Gateway (HTTP API) plus Spring Cloud Gateway service | Gateway service does JWT validation and business authorization |
| Entra ID / B2C | Amazon Cognito user pool | Groups ADMIN, STAFF, CUSTOMER; app clients for the web UI and for service-to-service OAuth |
| Key Vault | Secrets Manager, SSM Parameter Store, KMS | See section 3 |
| Azure SQL / PostgreSQL | RDS PostgreSQL 16 | Order service only |
| Cosmos DB / Table Storage | DynamoDB | User, product, inventory, notification services |
| Service Bus | SQS plus dead-letter queue | Order events |
| Blob Storage (Hot/Cool/Archive) | S3 (Standard / Standard-IA / Glacier) | Lifecycle rules, section 4 |
| Static Web Apps / Front Door | S3 plus CloudFront | Frontend |
| Azure Container Registry | ECR | Scan on push, immutable tags |
| Azure Monitor / Application Insights | OpenTelemetry tracing into Jaeger, CloudWatch Logs, Metrics, Alarms, Container Insights, Dashboard, API access logs | Section 5 |
| Azure Backup | AWS Backup, DynamoDB point-in-time recovery, RDS automated backups | Section 4 |
| Cost Management budgets | AWS Budgets | $40 monthly |
| Azure Policy / Defender | CloudTrail, ECR scanning, Trivy | Section 3 |
| Azure DevOps / GitHub Actions | GitHub Actions | Section 2 |

## 1. Architecture and rationale

```
Browser -> CloudFront (S3 static frontend)
Browser -> API Gateway (HTTP API) -> VPC Link -> internal Application Load Balancer -> api-gateway service (Spring Cloud Gateway, ECS)
                                       |-> user-service         -> DynamoDB (prod_ user tables)
                                       |-> product-service      -> DynamoDB + S3 image bucket
                                       |-> inventory-service    -> DynamoDB
                                       |-> order-service        -> RDS PostgreSQL, SQS (order events)
                                       |-> notification-service -> DynamoDB, SES
Sign-in: Cognito hosted UI (authorization code flow). The gateway validates the JWT on every call.
```

Each domain is its own Spring Boot REST service with its own datastore, so a catalog change does not redeploy ordering, and a failure in notifications does not stop checkout. Fargate removes host management. Orders use PostgreSQL because they need transactions and constraints; the other services use DynamoDB because their access is key-based and it scales to zero idle cost. Order events go through SQS so notification delivery is decoupled from checkout, with a dead-letter queue after 5 failed receives.

Database-per-service at the table level: each service is only given its own table names, and DynamoDB services are separated by IAM and table naming, not by separate accounts.

## 2. DevSecOps pipeline

Each service repository runs `.github/workflows/aws.yml`:

1. `mvn -B verify` builds and runs unit tests with a JaCoCo coverage report.
2. SonarQube Cloud analysis with quality gate wait (needs `SONAR_ORG` and `SONAR_PROJECT_KEY` variables, see limitation below).
3. Trivy source scan (vulnerabilities and secrets) and Trivy container scan before anything is pushed.
4. On `main`: build image, push to ECR (immutable tags, scan on push), register a new ECS task definition revision, update the service and wait for rollout.

Limitation: SonarCloud already runs automatic analysis on all eight repositories. Enabling the CI quality gate in `aws.yml` made the pipeline fail while Automatic Analysis was on, so the CI Sonar step is currently disabled. To enable it, turn off Automatic Analysis for each project in SonarCloud (Administration, Analysis Method), then set the two variables. Trivy covers dependency vulnerability scanning; OWASP Dependency-Check is not added.

## 3. Security, IAM and secrets

- **Authentication:** Cognito issues JWTs. The gateway rejects unsigned, expired or wrong-client tokens (verified: forged and anonymous requests return 401).
- **RBAC:** roles come from Cognito groups (`ADMIN`, `STAFF`, `CUSTOMER`) and a `SERVICE` role for machine clients. Catalog writes and inventory require ADMIN or STAFF. Customers can only read and create their own orders; order access is checked against the customer id from the user service.
- **Service-to-service:** Cognito client-credentials app clients per service. Secrets are injected into containers as ECS secrets.
- **Secrets:** the RDS master password is managed by Secrets Manager. Cognito client secrets are stored in SSM Parameter Store. No secrets are in the repositories; Trivy scans for them.
- **Encryption:** RDS storage is encrypted with KMS, DynamoDB is encrypted at rest, SQS uses SSE, S3 buckets use SSE-S3, and CloudFront and API Gateway enforce TLS. The images bucket denies non-TLS access.
- **Network:** the database is not publicly accessible. Frontend and backup buckets block public access; only the product image prefix `products/*` is public-read.
- **Audit:** CloudTrail trail `luxeretail-prod` with log file validation writes to a private S3 bucket.
- **Not implemented:** AWS WAF (not supported on HTTP APIs; would need CloudFront in front of the API), customer-managed KMS keys, and Cognito MFA.

### Shared responsibility

| AWS is responsible for | LuxeRetail is responsible for |
|---|---|
| Physical data centres, hypervisor, Fargate host patching, managed service availability | Application code and its dependencies (Maven, Trivy and Sonar findings) |
| RDS and DynamoDB engine patching and durability | IAM policies, Cognito groups and who holds them |
| S3, SQS and Cognito service availability | Secrets handling, rotation and not committing credentials |
| Encryption capability and certificates | Enabling encryption and backups, retention settings, restore testing |
| Global infrastructure | Budget alerts, log review, incident response, base image updates |

## 4. Data management and resilience

Targets (single region, as built): **RPO 5 minutes, RTO 2 hours** for DynamoDB data; **RPO 24 hours, RTO 2 hours** for orders (RDS).

| Data | Protection | Recovery |
|---|---|---|
| DynamoDB (20 tables) | **Live change:** point-in-time recovery on all tables (35-day window) plus daily AWS Backup copies kept 35 days | Restore to a new table at any second in the window, repoint `DYNAMODB_TABLE_PREFIX` or table names, redeploy |
| RDS orders | Automated daily backup, **1-day retention** (free-tier account cannot exceed 1), daily AWS Backup copy kept 35 days, deletion protection on, encrypted | Restore snapshot to a new instance, update `SPRING_DATASOURCE_URL` |
| Product images | S3 versioning on, lifecycle moves to Intelligent-Tiering after 60 days | Restore previous object version |
| Backup bucket | Versioned; lifecycle: Standard, then Standard-IA at 30 days, then Glacier at 90 days; noncurrent versions expire at 180 days | Retrieve from Glacier (hours) |
| Frontend | Rebuildable from Git; static files in S3 | `npm run build`, `aws s3 sync`, CloudFront invalidation |
| Infrastructure | CloudFormation template in Git | Recreate stack in region, redeploy images from ECR |
| Order events | SQS with dead-letter queue, alarm when DLQ is not empty | Replay from the DLQ |

Availability: an internal Application Load Balancer spreads requests across the gateway tasks in two subnets and stops sending traffic to a task that fails its readiness check. It is reachable only through the API Gateway VPC Link. ECS keeps tasks running and replaces failed ones. Gateway and order services scale from 1 to 2 tasks at 60% CPU.

**Multi-region disaster recovery:** the intended design is cross-region copies of AWS Backup recovery points and S3 replication to a second region, with a stack redeploy there (target RPO 24 hours, RTO 8 hours). It is **not implemented**: this account's organization service control policy explicitly denies resource creation outside `ap-southeast-2`, so a vault in `ap-southeast-1` was refused. The design is documented so it can be enabled if the policy allows it. Related single-region gaps: RDS is single-AZ and DynamoDB backups are in-region only.

## 5. FinOps and observability

- **Budget:** AWS Budgets `luxeretail-prod`, **$40 per month**, emails the budget address set in the stack. The stack is sized small (db.t4g.micro, Fargate 0.25 vCPU tasks, CloudFront price class 100).
- **Cost controls:** auto-scaling caps at 2 tasks, logs expire after 30 days, S3 lifecycle tiering, untagged ECR images expire after 1 day, services can be scaled to zero between demonstrations.
- **Logs:** each service logs to `/ecs/luxeretail-prod/<service>` (30-day retention). **Live change:** API Gateway access logs go to `/aws/apigateway/luxeretail-prod` with request id, status and latency.
- **Metrics and alarms:** 23 alarms to SNS topic `luxeretail-prod-alerts`: per service "service down" (no CPU metrics for 3 minutes), CPU above 85%, memory above 85%; RDS CPU, free storage and connections; gateway errors; dead-letter queue not empty. A CloudWatch dashboard `luxeretail-prod` shows the key graphs.
- **Health:** `/actuator/health` and `/health/<service>` through the gateway.
- **Tracing (OpenTelemetry):** every service includes `spring-boot-starter-opentelemetry` and exports spans over OTLP/HTTP to a Jaeger service (`jaeger.luxeretail.internal:4318`) running on the same ECS cluster. W3C `traceparent` headers link a request across the gateway and the downstream service, so one trace shows the whole call. Sampling is `TRACING_SAMPLING_PROBABILITY=1.0` in ECS and 0.0 by default for local runs and tests. The Jaeger UI is on port 16686 and is open only to the CIDR in the `TraceUiCidr` stack parameter; find the task's public IP in the ECS console after a restart. Jaeger uses in-memory storage, so traces are lost when it restarts.
- **Container Insights:** enabled on the cluster for per-service CPU, memory, network and task metrics.
- **Not implemented:** durable trace storage (a backend such as OpenSearch or Cassandra for Jaeger) and X-Ray, which was deliberately not used.
- **Alert delivery:** the SNS email subscription must be confirmed by its owner; until then alarms notify nobody.

## 6. Operations

- Deploy: push to `main` of a service repo; the pipeline rolls out and waits for stability.
- Frontend: build with `NEXT_PUBLIC_GATEWAY_URL`, `NEXT_PUBLIC_COGNITO_DOMAIN`, `NEXT_PUBLIC_COGNITO_CLIENT_ID`, then sync `out/` to the frontend bucket and invalidate CloudFront.
- Restore drill: restore a DynamoDB table to a point in time into a new table and compare counts; restore the latest RDS snapshot to a new instance. Not yet exercised.

## 7. Known gaps

1. CI Sonar quality gate disabled (conflict with Automatic Analysis).
2. No OWASP Dependency-Check (Trivy only).
3. Jaeger has no persistent storage.
4. No cross-region DR (blocked by organization policy); RDS single-AZ with 1-day automated retention (free-tier limit).
4b. Jaeger traces are in memory only and are lost on restart.
5. No WAF, no MFA, no customer-managed KMS keys.
6. Public product listing allows `storefront=false`, which exposes unpublished products; needs a staff-only check.
7. Restore procedures not yet tested.

## 8. Infrastructure as code

The template covers everything above. Two rules keep stack updates safe:

- The deploy pipelines move each service to a new image outside CloudFormation. The template therefore takes the running image of each service as a parameter (`ApiGatewayImage`, `UserServiceImage`, and so on). `cloudformation/current_images.py` prints the current values and the infrastructure workflow passes them, so a stack update never puts a service back on the `bootstrap` tag.
- Set the GitHub environment variables `CALLBACK_URL` and `CORS_ALLOWED_ORIGINS` to the CloudFront URL (`FrontendUrl` stack output), and `TRACE_UI_CIDR` to the operator IP as `x.x.x.x/32`, so a workflow run keeps the Cognito callback, CORS and trace UI access.

The frontend bucket, CloudFront distribution, CloudFront access control and CloudTrail resources carry `Retain` so a stack change cannot delete the site or audit logs.
