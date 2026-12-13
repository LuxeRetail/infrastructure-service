# Deploy LuxeRetail with CloudFormation and GitHub Actions

This guide uses one CloudFormation stack, `luxeretail-trial`, in `ap-southeast-2`. It provisions the six backend ECS services, network, ECR, 20 DynamoDB tables, RDS, Cognito, SQS, SES sender, monitoring, private backup bucket, and public product image bucket. The frontend is separate. [build.py](build.py) generates the deployment template from [dynamodb-tables.json](dynamodb-tables.json), and checks run in CI.

Create the artifact bucket and GitHub OIDC infrastructure role manually in steps 2 and 3. GitHub Actions creates the application stack; email verification and GitHub settings also require manual setup. The HTTP API provides an AWS HTTPS URL, so no domain or ACM certificate is required. This deployment uses GitHub OIDC: there are no AWS access key IDs or secret access keys in GitHub. The only repository secret in the service workflows is the Sonar token.

**Account prerequisite:** AWS projects created through the new Free account experience can show **Feature unavailable** on IAM → Identity Providers. This was observed in the LuxeRetail project. GitHub OIDC and this pipeline need that feature. AWS says activating advanced features first requires upgrading to a Paid Plan, and activation cannot be reversed. Remaining Free Tier credits may still apply to eligible usage, but charges beyond credits become payable. Do not run the infrastructure pipeline until the account plan and IAM availability are resolved. [Advanced features](https://docs.aws.amazon.com/accounts/latest/reference/activate-advanced-features.html), [AWS account plans](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier-plans.html).

## Credit budget and deployment size

Your current starting balance is **$100**, so plan against that amount. Check its expiry in your AWS account before deploying. AWS offers eligible new accounts $100 at signup and up to $100 more for completing eligible activities; the additional credit is not automatic. A Free plan ends after six months or when credits run out. The account can then lose access to its resources unless upgraded. [AWS Free Tier FAQ](https://aws.amazon.com/free/free-tier-faqs/).

This stack is sized for a short demonstration. It creates six Fargate task definitions at **0.25 vCPU and 1 GiB each**, initially with **zero running tasks**. The single-AZ PostgreSQL `db.t4g.micro` matches an RDS class AWS lists for its Free plan, and the 20 DynamoDB tables plus two indexes use **22 provisioned RCUs and 22 WCUs**, within DynamoDB's 25 RCU/25 WCU monthly free allowance if no other workloads use it. [RDS Free Tier](https://aws.amazon.com/rds/free/), [DynamoDB pricing](https://aws.amazon.com/dynamodb/pricing/).

Budget for **RDS, S3, Cloud Map, Secrets Manager, logs and storage** even while ECS desired count is zero. API Gateway requests and Cognito machine-to-machine token requests add usage charges. Once six tasks run, Fargate charges for requested CPU and memory for every running second, and their public IPv4 addresses can also incur hourly charges. AWS says Cognito M2M token requests have no free tier. With $100 in credits, use the complete deployment for short test sessions and stop the six ECS tasks afterward. [Fargate pricing](https://aws.amazon.com/fargate/pricing/), [public IPv4 pricing](https://aws.amazon.com/vpc/pricing/), [Cognito pricing](https://aws.amazon.com/cognito/pricing/).

The stack's monthly budget defaults to **$10 gross usage**. Set `MONTHLY_BUDGET_USD` in the infrastructure GitHub environment if you need a different alert threshold. A budget email is an alert, not a service stop. Run the complete stack for testing, then set all ECS services to zero and remove the stack when the demonstration is finished. RDS continues using credits while tasks are stopped. Use [AWS Pricing Calculator](https://calculator.aws/) with region `ap-southeast-2` and your intended running hours before applying.

## 1. Choose the account and region

1. Sign in to the AWS account you will use for the trial. Enable MFA for your administrator. Set the console region to **Asia Pacific (Sydney), `ap-southeast-2`**.
2. Record the 12-digit account ID. Confirm your $100 credit balance and expiry in the AWS Console **Cost and Usage** widget or **Billing and Cost Management → Credits**, whichever is shown for your account. The stack has billable RDS, storage and authentication resources even before application traffic.
3. Use an AWS account that does not already contain resources with names `luxeretail-trial-*` or the 20 DynamoDB table names. If an older deployment exists, migrate/import those resources before deploying this stack.

## 2. Create the CloudFormation template artifact bucket

In **S3 → Create bucket**, choose a globally unique name such as `luxeretail-trial-cfn-YOUR-ACCOUNT-ID`. Keep all **Block Public Access** settings on, enable versioning and default SSE-S3 encryption. Record the bucket name as `CFN_ARTIFACT_BUCKET`. It stores the uploaded CloudFormation template. Do not use it for product images.

## 3. Bootstrap GitHub OIDC and the infrastructure role

In **IAM → Identity providers → Add provider**, choose **OpenID Connect**. Provider URL: `https://token.actions.githubusercontent.com`. Audience: `sts.amazonaws.com`. If the provider already exists in this account, use it. Record its ARN as `GITHUB_OIDC_PROVIDER_ARN`.

Create an IAM role named `luxeretail-trial-infrastructure-github` with this trust policy. Replace `ACCOUNT_ID` and `GITHUB_OWNER`. The repository must actually be named `infrastructure-service`, and the workflow uses the GitHub environment `trial`.

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Principal": {"Federated": "arn:aws:iam::ACCOUNT_ID:oidc-provider/token.actions.githubusercontent.com"},
    "Action": "sts:AssumeRoleWithWebIdentity",
    "Condition": {"StringEquals": {
      "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
      "token.actions.githubusercontent.com:sub": "repo:GITHUB_OWNER/infrastructure-service:environment:trial"
    }}
  }]
}
```

For the first trial deployment, attach `AdministratorAccess` to this infrastructure role. It must create IAM roles and policies, network, data and compute resources. Restrict the GitHub `trial` environment to the `main` branch and require a reviewer if your GitHub plan supports it. After the stack is established, replace this broad bootstrap policy with a scoped CloudFormation service role and artifact bucket access. The six **service** deploy roles created by the stack are scoped to their own deployment resources. [GitHub OIDC for AWS](https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws).

## 4. Set infrastructure GitHub variables

In the `infrastructure-service` GitHub repository, open **Settings → Environments → New environment**, name it `trial`, and restrict deployments to `main`. Add these **environment variables** under `trial`:

| Variable | Value |
|---|---|
| `AWS_REGION` | `ap-southeast-2` |
| `AWS_INFRA_ROLE_ARN` | ARN of `luxeretail-trial-infrastructure-github` |
| `GITHUB_OIDC_PROVIDER_ARN` | ARN from step 3 |
| `GITHUB_OWNER` | Exact GitHub user or organization owning all seven repositories |
| `CFN_ARTIFACT_BUCKET` | Private bucket from step 2 |
| `BUDGET_EMAIL` | Your alert email |
| `SES_FROM_EMAIL` | Email address you will verify for SES |
| `IMAGE_BUCKET_NAME` | Globally unique lowercase name, e.g. `luxeretail-trial-images-ACCOUNT_ID` |
| `BACKUP_BUCKET_NAME` | Different globally unique lowercase name, e.g. `luxeretail-trial-backup-ACCOUNT_ID` |
| `CALLBACK_URL` | Exact frontend OAuth callback URL; optional until frontend is ready |
| `CORS_ALLOWED_ORIGINS` | Exact frontend origin; optional until frontend is ready |
| `MONTHLY_BUDGET_USD` | Optional gross-cost alert threshold; default is `10` |

These are variables, not credentials. **Do not add `AWS_ACCESS_KEY_ID` or `AWS_SECRET_ACCESS_KEY` as GitHub secrets.** `AWS_INFRA_ROLE_ARN` is an identifier, not a secret. [GitHub variables and secrets](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-secrets).

## 5. Run the infrastructure pipeline

1. Push this `infrastructure-service` repository to `main`. On push, **AWS infrastructure → validate** generates the template and checks its structure; it does not create AWS resources.
2. Open **Actions → AWS infrastructure → Run workflow**, select `main`, choose `plan`. The workflow uploads the template and creates a **CloudFormation change set without executing it**.
3. In AWS **CloudFormation → Stacks → luxeretail-trial → Change sets**, review every create/update/delete. Copy the change set ARN.
4. Run the same workflow again with action `apply` and paste that ARN into `change_set_id`. This executes exactly that change set and waits for the stack to finish. The workflow then copies Product, Order and Notification Cognito client secrets into SSM SecureString parameters and displays nonsecret stack outputs.
5. Confirm the SNS subscription email and verify `SES_FROM_EMAIL` in SES. In the SES sandbox, also verify any test recipient.

The initial stack creates ECS services with **desired count zero** and an unpulled `bootstrap` image tag. Each service pipeline later publishes a scanned image and starts its service. A change to CloudFormation service properties after CI deployment can cause drift or reset a task definition; review later infrastructure change sets with that in mind.

## 6. Record the API URL and prepare image access

In **CloudFormation → Stacks → luxeretail-trial → Outputs**, copy `ApiEndpoint`. It is an AWS-managed HTTPS URL such as `https://API_ID.execute-api.ap-southeast-2.amazonaws.com`. The HTTP API sends requests through a private VPC Link and Cloud Map to the gateway task. No domain, Route 53 record, or ACM certificate is needed. The URL becomes usable after the gateway service deploys and starts.

The product image bucket grants public `GetObject` only for `products/*`. AWS account or organization S3 Block Public Access settings can override this bucket policy. Check them before the first stack deploy. Keep the artifact and backup buckets private. If your account requires all buckets private, use CloudFront with origin access control before deploying images. [AWS Block Public Access precedence](https://docs.aws.amazon.com/AmazonS3/latest/userguide/configuring-block-public-access-account.html).

## 7. Configure the six service repositories

Repeat for `user-service`, `product-service`, `inventory-service`, `order-service`, `notification-service`, and `api-gateway`. Their repository names must match exactly. In each repository:

1. **Settings → Environments → New environment → `trial`**, restrict to `main`.
2. Add these **environment variables**: `AWS_REGION=ap-southeast-2`, `ECS_CLUSTER=luxeretail-trial`, `ECS_SERVICE=REPOSITORY_NAME`, `ECR_REPOSITORY=luxeretail-trial/REPOSITORY_NAME`, and `AWS_DEPLOY_ROLE_ARN` from the matching CloudFormation output (for example, `ProductServiceGithubRoleArn`).
3. Under **Settings → Secrets and variables → Actions → Variables**, add repository variables `SONAR_ORG` and `SONAR_PROJECT_KEY`. Under **Secrets**, add repository secret `SONAR_TOKEN` from the matching Sonar project.
4. Add repository variable `ENABLE_AWS_DEPLOY=true` only after the stack, Sonar project, and environment variables exist. This value must be a **repository variable** because the workflow checks it before entering the `trial` environment.
5. Push each service to `main` in this order: User, Product, Inventory, Order, Notification, Gateway. Their workflows run Maven, Sonar, Trivy, ECR publish, owned migrations, ECS rollout and revision verification. Product's image includes the S3 upload endpoint.

No AWS credentials are stored in any service repository. Service GitHub roles are created by CloudFormation and trusted for `repo:GITHUB_OWNER/REPOSITORY_NAME:environment:trial` only.

### Copy each stack output to the matching GitHub repository

Find the values in **AWS Console → CloudFormation → Stacks → luxeretail-trial → Outputs** after the infrastructure `apply` run. In each GitHub repository, open **Settings → Environments → trial → Environment variables**. Copy the value from the left column into variable `AWS_DEPLOY_ROLE_ARN` in the repository on the right. Do not swap roles between repositories.

| CloudFormation output | GitHub repository |
|---|---|
| `UserServiceGithubRoleArn` | `LuxeRetail/user-service` |
| `ProductServiceGithubRoleArn` | `LuxeRetail/product-service` |
| `InventoryServiceGithubRoleArn` | `LuxeRetail/inventory-service` |
| `OrderServiceGithubRoleArn` | `LuxeRetail/order-service` |
| `NotificationServiceGithubRoleArn` | `LuxeRetail/notification-service` |
| `ApiGatewayGithubRoleArn` | `LuxeRetail/api-gateway` |

For **each** of those six repositories, also put `AWS_REGION=ap-southeast-2`, `ECS_CLUSTER=luxeretail-trial`, `ECS_SERVICE=` followed by that repository's name, and `ECR_REPOSITORY=luxeretail-trial/` followed by the same name in **trial → Environment variables**. Put `SONAR_ORG` and that repository's `SONAR_PROJECT_KEY` in **Settings → Secrets and variables → Actions → Variables**, and put its Sonar token in **Actions → Secrets** as `SONAR_TOKEN`. The token comes from Sonar, not AWS. Finally set repository variable `ENABLE_AWS_DEPLOY=true`. A push to `main` runs the workflow; its Sonar gate runs on a main push even before AWS deployment is enabled, so set the Sonar values first.

The stack's `UserPoolId`, `WebClientId` and `CognitoDomain` outputs are for a future frontend OAuth configuration. `ApiEndpoint` is the backend URL; copy it to your frontend API configuration when that UI is implemented. `ImageBucketName` is where Product uploads images. The infrastructure pipeline copies Cognito M2M secrets into SSM, and RDS manages the database password in Secrets Manager; **do not copy those secret values into GitHub**.

## 8. Verify the application

Check ECS cluster `luxeretail-trial`: all six services should have one running task and no service should use a `bootstrap` image. Check `/actuator/health/readiness` through HTTPS, then sign in through Cognito. Assign test users to ADMIN, STAFF or CUSTOMER groups. Create a product and upload an image with `POST /api/products/{id}/image` as multipart `file`. Confirm Product GET returns the URL, the object exists under `products/{id}/` in `IMAGE_BUCKET_NAME`, and the image URL loads publicly. Check RDS orders, SQS messages, Notification logs, SES delivery and CloudWatch alarms separately. A green infrastructure pipeline proves resource creation, not application health.

The current `frontend` directory is a Next.js starter page. This stack deploys the **backend** only; a storefront/admin UI and its hosting are separate work before a customer-facing project is complete.

## 9. Pause and cleanup

Set `ENABLE_AWS_DEPLOY=false` in each service repository before pausing. Use ECS to set each service desired count to zero. RDS, S3, ECR, Cognito and logs may still cost money. CloudFormation retains DynamoDB tables and S3 buckets and snapshots RDS on stack deletion; inspect and deliberately clean retained data separately. Do not delete the stack or artifact bucket until you have reviewed data and costs.

## Resource inventory

The stack template contains 131 resources: VPC, two public and two database subnets, internet gateway and public route, HTTP API and VPC Link, task and database security groups, six ECR repositories, six task definitions, six ECS services, six Cloud Map services, six task roles and six execution roles, six service GitHub deployment roles, 20 DynamoDB tables, one PostgreSQL RDS instance, SQS queue and DLQ, Cognito pool/domain/clients/groups, SES sender, two S3 buckets and bucket policies, CloudWatch logs/alarms/dashboard, SNS alerts and a monthly budget. [build.py](build.py) generates the exact properties and individual logical IDs. The schema names, owners and indexes are in [dynamodb-tables.json](dynamodb-tables.json).
